import hashlib
import hmac
import json
import os
import re
import time
import math
import datetime as dt
from zoneinfo import ZoneInfo
import secrets
import random
import base64
import copy
import copy
import mimetypes
import codecs
import asyncio
import aiohttp
from collections import OrderedDict

from pathlib import Path
from urllib.parse import parse_qsl, quote
from decimal import Decimal

import aiosqlite
from fastapi import FastAPI, Header, HTTPException, Depends
from fastapi.responses import FileResponse, Response, RedirectResponse
from pydantic import BaseModel


BOT_TOKEN = os.getenv('BOT_TOKEN', '').strip()
MARKETCSGO_API_KEY = os.getenv('MARKETCSGO_API_KEY', '').strip()
MARKETCSGO_API_KEY_2 = os.getenv('MARKETCSGO_API_KEY_2', '').strip()
DB_PATH = os.getenv('DB_PATH', 'jakoni.sqlite3')
BOT_USERNAME = os.getenv(
    'BOT_USERNAME',
    'jakonigifts_bot'
).strip().lstrip('@')
TELEGRAM_WEBHOOK_SECRET = os.getenv('TELEGRAM_WEBHOOK_SECRET', '').strip()
TELEGRAM_STAR_RATE_NUM = 12  # 1 Telegram Star = 1.2 internal 🌑
TELEGRAM_STAR_RATE_DEN = 10
TELEGRAM_STAR_PACKAGES = (50, 100, 250, 500, 1000, 2500, 5000)
TELEGRAM_STAR_MIN_DEPOSIT = 10
TELEGRAM_STAR_MAX_DEPOSIT = 5000

BASE_DIR = Path(__file__).parent
WEB_DIR = BASE_DIR / 'webapp'

APP_EDITION = 'JAKONI UP — Full Reference Reconstruction'
app = FastAPI(title=APP_EDITION)
# Normalize image URLs before route matching; keep normal FastAPI slash
# behavior unchanged for the rest of the application's API.

@app.middleware('http')
async def image_route_diagnostics(request, call_next):
    path = request.scope.get('path', '')
    # Do not rewrite the ASGI path here. Both /api/skin-image and
    # /api/skin-image/ are explicitly registered below; rewriting can make
    # Starlette issue a 307 and Telegram WebView may not follow it for images.
    global _last_memory_log_at
    now_mono = time.monotonic()
    if now_mono - _last_memory_log_at >= 60:
        _last_memory_log_at = now_mono
        rss = _process_memory_mb()
        if rss is not None:
            print(f'[JAKONI_MEMORY] rss_mb={rss} image_locks={len(_skin_image_locks)} image_map={len(_catalog_images)}')
    response = await call_next(request)
    if path.startswith('/api/skin-image') or path.startswith('/static/skins/'):
        response.headers.setdefault('X-JAKONI-Image-Route', 'webapp')
        if response.status_code in (301, 302, 303, 307, 308):
            location = response.headers.get('location', '')
            print(f'[JAKONI_IMAGE_REDIRECT] status={response.status_code} path={path} location={location!r} scheme={request.url.scheme} forwarded_proto={request.headers.get("x-forwarded-proto", "")}')
    return response

WEB_DIR.mkdir(parents=True, exist_ok=True)

# Постоянный файловый кэш изображений. При наличии Railway Volume он хранится
# в отдельном каталоге Volume, а не внутри исходников webapp.
_VOLUME_MOUNT_PATH = os.getenv('RAILWAY_VOLUME_MOUNT_PATH', '').strip()
SKIN_IMAGE_DIR = (Path(_VOLUME_MOUNT_PATH).expanduser() / 'jakoni_skin_images') if _VOLUME_MOUNT_PATH else (WEB_DIR / 'skins')
SKIN_IMAGE_DIR.mkdir(parents=True, exist_ok=True)
SKIN_CATALOG_INDEX_PATH = (Path(_VOLUME_MOUNT_PATH).expanduser() / 'jakoni_skin_catalog_index.json') if _VOLUME_MOUNT_PATH else (BASE_DIR / '.jakoni_skin_catalog_index.json')

def _skin_image_file_from_url(url):
    value = str(url or '').strip()
    prefix = '/static/skins/'
    if not value.startswith(prefix):
        return None
    filename = Path(value[len(prefix):].replace('\\', '/'))
    if filename.is_absolute() or len(filename.parts) != 1 or filename.name in ('', '.', '..'):
        return None
    return SKIN_IMAGE_DIR / filename.name
# Bound per-image synchronization objects to prevent unbounded growth.
_skin_image_locks = OrderedDict()
_SKIN_IMAGE_LOCK_LIMIT = 256
_skin_image_download_semaphore = asyncio.Semaphore(8)
_last_memory_log_at = 0.0


def _process_memory_mb():
    """Return resident memory from procfs without allocating large objects."""
    try:
        with open('/proc/self/status', 'r', encoding='ascii') as status_file:
            for line in status_file:
                if line.startswith('VmRSS:'):
                    return round(int(line.split()[1]) / 1024, 1)
    except (OSError, ValueError, IndexError):
        pass
    return None


# Serve static files through a small path resolver instead of relying on one
# deployment layout. Railway/GitHub deployments may place the `webapp` folder
# either beside this module or one level above it. Resolve both layouts safely.
@app.get('/static/{asset_path:path}')
async def serve_static_asset(asset_path: str):
    relative = Path(str(asset_path or '').replace('\\', '/'))
    if relative.is_absolute() or any(part in ('..', '') for part in relative.parts):
        raise HTTPException(404, 'Файл не найден')

    candidates = [WEB_DIR / relative, BASE_DIR / relative]
    if relative.parts and relative.parts[0] == 'skins' and len(relative.parts) == 2:
        candidates.insert(0, SKIN_IMAGE_DIR / relative.parts[1])
    # Backward compatibility for old case image URLs saved in SQLite.
    if relative.parts and relative.parts[0] == 'cases':
        candidates.extend((WEB_DIR / 'assets' / relative, BASE_DIR / 'webapp' / 'assets' / relative))
    # Some earlier deployments stored assets at the repository root.
    if relative.parts and relative.parts[0] == 'assets':
        candidates.extend((BASE_DIR / 'webapp' / relative, WEB_DIR / relative))

    for candidate in candidates:
        try:
            resolved = candidate.resolve()
            allowed_roots = (BASE_DIR.resolve(), WEB_DIR.resolve(), SKIN_IMAGE_DIR.resolve())
            if not any(resolved.is_relative_to(allowed_root) for allowed_root in allowed_roots):
                continue
            if resolved.is_file():
                media_type = mimetypes.guess_type(str(resolved))[0] or 'application/octet-stream'
                return FileResponse(
                    resolved,
                    media_type=media_type,
                    headers={'Cache-Control': 'public, max-age=86400', 'X-Content-Type-Options': 'nosniff'}
                )
        except (OSError, RuntimeError, ValueError):
            continue

    # Recover stale local skin-image paths after a redeploy by resolving the item
    # name from feature tables and rebuilding the file through the shared resolver.
    if relative.parts and relative.parts[0] == 'skins':
        stale_url = '/static/' + relative.as_posix()
        item_name = ''
        try:
            async with aiosqlite.connect(DB_PATH, timeout=30) as con:
                # The catalogue is the primary source for cached skin paths.
                cur = await con.execute(
                    'SELECT market_hash_name FROM upgrade_catalog WHERE image_url=? LIMIT 1',
                    (stale_url,)
                )
                row = await cur.fetchone()
                if row and row[0]:
                    item_name = str(row[0])

                # Older inventory records can contain the cached path even if
                # their catalogue row has since been replaced.
                if not item_name:
                    cur = await con.execute(
                        'SELECT item_name FROM user_inventory WHERE item_image=? AND item_name<>\'\' LIMIT 1',
                        (stale_url,)
                    )
                    row = await cur.fetchone()
                    if row and row[0]:
                        item_name = str(row[0])

                if not item_name:
                    cur = await con.execute(
                        'SELECT market_hash_name FROM race_skin_catalog WHERE image_url=? LIMIT 1',
                        (stale_url,)
                    )
                    row = await cur.fetchone()
                    if row and row[0]:
                        item_name = str(row[0])

                if not item_name:
                    cur = await con.execute(
                        'SELECT item_name FROM drop_feed WHERE item_image=? AND item_name<>\'\' LIMIT 1',
                        (stale_url,)
                    )
                    row = await cur.fetchone()
                    if row and row[0]:
                        item_name = str(row[0])

                if not item_name:
                    cur = await con.execute(
                        'SELECT prize_name FROM giveaways WHERE prize_image_url=? AND prize_name<>\'\' LIMIT 1',
                        (stale_url,)
                    )
                    row = await cur.fetchone()
                    if row and row[0]:
                        item_name = str(row[0])

                if not item_name:
                    cur = await con.execute(
                        'SELECT skin_name FROM race_prizes WHERE skin_image_url=? AND skin_name<>\'\' LIMIT 1',
                        (stale_url,)
                    )
                    row = await cur.fetchone()
                    if row and row[0]:
                        item_name = str(row[0])

                if not item_name:
                    cur = await con.execute(
                        'SELECT output_name FROM contract_history WHERE output_image=? AND output_name<>\'\' LIMIT 1',
                        (stale_url,)
                    )
                    row = await cur.fetchone()
                    if row and row[0]:
                        item_name = str(row[0])

        except Exception as exc:
            print(f'[JAKONI] stale skin path lookup failed: {type(exc).__name__}')

        if item_name:
            # Resolve stale DB paths in-place. Avoid a 307 -> API -> 307 chain
            # for every inventory image after a Railway redeploy.
            return await skin_image_proxy(item_name)

    raise HTTPException(404, 'Статический файл не найден')


# =========================================================
# КЕЙСЫ
# =========================================================

CASES = [
    {'id': 'starter', 'case_image_url': '/static/assets/cases/case-starter.png', 'name': 'ПЕРВЫЙ ДРОП', 'emoji': '🟣', 'case_market_name': 'Kilowatt Case', 'price': 4200, 'lo': 300, 'hi': 5600, 'color': '#8065ff', 'items': [('P90 | Straight Dimes', 'SMG', 326, 326), ('Nova | Core', 'Shotgun', 325, 325), ('Sticker | Cxzi | Austin 2025', 'Sticker', 300, 300), ('Sticker | SunPayus (Glitter) | Paris 2023', 'Sticker', 300, 300), ('SSG 08 | Mainframe 001', 'Sniper', 1000, 1000), ('USP-S | PC-GRN', 'Pistol', 2000, 2000), ('M4A1-S | Wash Me Please', 'Rifle', 2000, 2000), ('Souvenir MP5-SD | Lab Rats', 'SMG', 2000, 2000), ('UMP-45 | Arctic Wolf', 'SMG', 3051, 3051), ('MAG-7 | Monster Call', 'Shotgun', 3100, 3100), ('MAC-10 | ensnared', 'SMG', 3800, 3800), ('USP-S | Faulty Wiring', 'Pistol', 4700, 4700), ('Nova | Toy Soldier', 'Shotgun', 5100, 5100), ('Five-SeveN | Dark Polymer', 'Pistol', 5600, 5600)]},
    {'id': 'bronze', 'case_image_url': '/static/assets/cases/case-bronze.png', 'name': 'БРОНЗОВЫЙ РЕЙД', 'emoji': '🥉', 'case_market_name': 'Recoil Case', 'price': 8700, 'lo': 700, 'hi': 13000, 'color': '#b9784b', 'items': [('Five-SeveN | Midnight Overlay', 'Pistol', 700, 700), ('Sticker | fame | Rio 2022', 'Sticker', 1500, 1500), ('Souvenir UMP-45 | Late Night Drive', 'SMG', 2000, 2000), ('PP-Bizon | Brass', 'SMG', 2600, 2600), ('Glock-18 | Block-18', 'Pistol', 3300, 3300), ('SG 553 | Dragon Tech', 'Rifle', 4000, 4000), ('USP-S | Flashback', 'Pistol', 4700, 4700), ('Desert Eagle | Trigger Discipline', 'Pistol', 5600, 5600), ('Galil AR | Galigator', 'Rifle', 6000, 6000), ('Glock-18 | Burial', 'Pistol', 6566, 6566), ('CZ75-Auto | Eco', 'Pistol', 6800, 6800), ('P250 | Best Wine', 'Pistol', 8300, 8300), ('MAC-10 | Derailment', 'SMG', 11295, 11295), ('Sticker | HEROIC (Gold) | Austin 2025', 'Sticker', 13000, 13000)]},
    {'id': 'gold', 'case_image_url': '/static/assets/cases/case-gold.png', 'name': 'ЗОЛОТОЙ СЕЙФ', 'emoji': '🥇', 'case_market_name': 'Dreams & Nightmares Case', 'price': 24500, 'lo': 3500, 'hi': 34000, 'color': '#e7b85c', 'items': [('AUG | Death by Puppy', 'Rifle', 3500, 3500), ('Sticker | Lost In Smoke (Foil)', 'Sticker', 5200, 5200), ('Galil AR | Vandal', 'Rifle', 6876, 6876), ('Zeus x27 | Charged Up', 'Other', 8600, 8600), ('UMP-45 | Scaffold', 'SMG', 10300, 10300), ('M4A1-S | Solitude', 'Rifle', 12000, 12000), ('M4A4 | Sheet Lightning', 'Rifle', 13500, 13500), ('UMP-45 | Arctic Wolf', 'SMG', 15400, 15400), ('Tec-9 | Snowfall', 'Pistol', 17000, 17000), ('MAC-10 | Saibā Oni', 'SMG', 18800, 18800), ('AK-47 | Midnight Laminate', 'Rifle', 19000, 19000), ('MAC-10 | Malachite', 'SMG', 22700, 22700), ('M4A1-S | Stratosphere', 'Rifle', 26500, 26500), ('M4A1-S | Black Lotus', 'Rifle', 30000, 30000), ('AK-47 | Ice Coaled', 'Rifle', 34000, 34000)]},
    {'id': 'platinum', 'case_image_url': '/static/assets/cases/case-platinum.png', 'name': 'ПЛАТИНОВЫЙ КОНТРАКТ', 'emoji': '💠', 'case_market_name': 'Spectrum 2 Case', 'price': 43200, 'lo': 6900, 'hi': 62000, 'color': '#6ed8e7', 'items': [('P90 | Module', 'SMG', 6900, 6900), ('MAC-10 | Last Dive', 'SMG', 9800, 9800), ('Sticker | Hard Cluck Life (Foil)', 'Sticker', 12700, 12700), ('P250 | Lotus Print', 'Pistol', 15600, 15600), ('AK-47 | Breakthrough', 'Rifle', 18525, 18525), ('Glock-18 | Moonrise', 'Pistol', 21400, 21400), ('M4A4 | Evil Daimyo', 'Rifle', 24200, 24200), ('USP-S | Cortex', 'Pistol', 27211, 27211), ('M4A1-S | Black Lotus', 'Rifle', 30000, 30000), ('AUG | Arctic Wolf', 'Rifle', 33000, 33000), ('USP-S | Purple DDPAT', 'Pistol', 33366, 33366), ('MP9 | Arctic Tri-Tone', 'SMG', 40049, 40049), ('StatTrak™ AWP | Duality', 'Sniper', 47599, 47599), ('M4A1-S | Nightmare', 'Rifle', 54786, 54786), ('P90 | Carved Stock', 'SMG', 62000, 62000)]},
    {'id': 'diamond', 'case_image_url': '/static/assets/cases/case-diamond.png', 'name': 'АЛМАЗНЫЙ УРОВЕНЬ', 'emoji': '💎', 'case_market_name': 'Gamma Case', 'price': 100700, 'lo': 13000, 'hi': 130000, 'color': '#67c9ff', 'items': [('P90 | Elite Build', 'SMG', 13000, 13000), ('FAMAS | Sergeant', 'Rifle', 20100, 20100), ('USP-S | Cortex', 'Pistol', 27358, 27358), ('MP7 | Abyssal Apparition', 'SMG', 34444, 34444), ('AK-47 | Phantom Disruptor', 'Rifle', 41500, 41500), ('M4A1-S | Electrum', 'Rifle', 48670, 48670), ('P250 | Visions', 'Pistol', 56000, 56000), ('M4A1-S | Party Animal', 'Rifle', 62900, 62900), ('Nova | Smart Gun', 'Shotgun', 70000, 70000), ('MP7 | Nemesis', 'SMG', 76569, 76569), ('Glock-18 | Reactor', 'Pistol', 77600, 77600), ('M4A1-S | Boreal Forest', 'Rifle', 91000, 91000), ('AWP | Fever Dream', 'Sniper', 103573, 103573), ('Dual Berettas | Retribution', 'Pistol', 116752, 116752), ('AUG | Lapis Gator', 'Rifle', 130000, 130000)]},
    {'id': 'elite', 'case_image_url': '/static/assets/cases/case-elite.png', 'name': 'ЭЛИТНЫЙ ЛУТ', 'emoji': '👑', 'case_market_name': 'Glove Case', 'price': 129500, 'lo': 23000, 'hi': 190000, 'color': '#e58bff', 'items': [('Galil AR | War Horn', 'Rifle', 23000, 23000), ('AWP | Exoskeleton', 'Sniper', 31500, 31500), ('Souvenir M4A1-S | Boreal Forest', 'Rifle', 40000, 40000), ('USP-S | Stainless', 'Pistol', 48500, 48500), ('AWP | Paw', 'Sniper', 56600, 56600), ('AUG | Death by Puppy', 'Rifle', 65560, 65560), ('AK-47 | Steel Delta', 'Rifle', 74194, 74194), ('Desert Eagle | Crimson Web', 'Pistol', 83996, 83996), ('SSG 08 | Ghost Crusader', 'Sniper', 90983, 90983), ('P90 | Rush Scarab', 'SMG', 99575, 99575), ('Desert Eagle | Night Storm', 'Pistol', 99999, 99999), ('Tec-9 | Devastator', 'Pistol', 121899, 121899), ('USP-S | Monster Mashup', 'Pistol', 144990, 144990), ('M4A1-S | Fatal Error', 'Rifle', 167134, 167134), ('Desert Eagle | Dragon Leader', 'Pistol', 190000, 190000)]},
    {'id': 'jackpot', 'case_image_url': '/static/assets/cases/case-jackpot.png', 'name': 'ДЖЕКПОТ 777', 'emoji': '🔥', 'case_market_name': 'CS:GO Weapon Case', 'price': 388800, 'lo': 45000, 'hi': 560000, 'color': '#ff6b7d', 'items': [('AUG | Momentum', 'Rifle', 45000, 45000), ('M4A1-S | Crystal', 'Rifle', 72704, 72704), ('AK-47 | Wasteland Rebel', 'Rifle', 101570, 101570), ('Souvenir Glock-18 | Nuclear Garden', 'Pistol', 129331, 129331), ('USP-S | Spiral', 'Pistol', 157838, 157838), ('AWP | Black Box', 'Sniper', 184419, 184419), ('M4A4 | Temukau', 'Rifle', 214944, 214944), ('Glock-18 | Gold Tooth', 'Pistol', 239655, 239655), ('AWP | LongDog', 'Sniper', 271333, 271333), ('★ Hand Wraps | Giraffe', 'Gloves', 299900, 299900), ('Souvenir AK-47 | Smooth Transition', 'Rifle', 300100, 300100), ('★ Navaja Knife | Night Stripe', 'Knife', 364999, 364999), ('★ Ursus Knife | Forest DDPAT', 'Knife', 429165, 429165), ('★ Bowie Knife | Bright Water', 'Knife', 492311, 492311), ('Desert Eagle | Cobalt Rust', 'Pistol', 560000, 560000)]},
    {'id': 'farm', 'case_image_url': '/static/assets/cases/case-farm.png', 'name': 'ФАРМ-КЕЙС', 'emoji': '🌱', 'case_market_name': 'Fracture Case', 'price': 1500, 'lo': 44, 'hi': 25000, 'color': '#35d6a2', 'items': [('MP9 | Pine', 'SMG', 44, 44), ('MP7 | Short Ochre', 'SMG', 44, 44), ('Zeus x27 | Swamp DDPAT', 'Other', 44, 44), ('Sawed-Off | Crimson Batik', 'Shotgun', 44, 44), ('Sealed Graffiti | Backstab (Frog Green)', 'Graffiti', 44, 44), ('SSG 08 | Grey Smoke', 'Sniper', 44, 44), ('P250 | Sleet', 'Pistol', 50, 50), ('R8 Revolver | Cobalt Grip', 'Pistol', 44, 44), ('AK-47 | Slate', 'Rifle', 25000, 25000)]}
]

PROMO_FREE_CASE = {'id': 'promo_free',
 'case_image_url': '/static/assets/cases/case-promo-free.png',
 'name': 'БЕСПЛАТНЫЙ ПРОМО-КЕЙС',
 'emoji': '🎁',
 'price': 0,
 'lo': 1000,
 'hi': 1800,
 'color': '#b12cff',
 'case_market_name': 'Operation Broken Fang Case',
 'items': []}

DAILY_FREE_CASE = {'id': 'daily_free',
 'case_image_url': '/static/assets/cases/case-daily-free.png',
 'name': 'ЕЖЕДНЕВНЫЙ БЕСПЛАТНЫЙ КЕЙС',
 'emoji': '🎉',
 'price': 0,
 'lo': 1000,
 'hi': 1800,
 'color': '#35d6a2',
 'case_market_name': 'Snakebite Case',
 'items': []}

_CASES_BASELINE = copy.deepcopy(CASES)


# =========================================================
# STEAM И КАТАЛОГ ИЗОБРАЖЕНИЙ CS2
# =========================================================

STEAM_APP_ID = 730
IMAGE_CACHE_TTL = 12 * 60 * 60
IMAGE_CATALOG_FAILURE_RETRY = 5 * 60

# One authoritative item-image catalogue: exact Steam market names, including wear
# and StatTrak/Souvenir variants. The second URL is only a mirror of the same feed.
SKIN_IMAGE_FEED_URLS = (
    'https://raw.githubusercontent.com/ByMykel/CSGO-API/main/public/api/en/skins_not_grouped.json',
    'https://raw.githubusercontent.com/ByMykel/CSGO-API/main/public/api/en/stickers.json',
    'https://raw.githubusercontent.com/ByMykel/CSGO-API/main/public/api/en/agents.json',
    'https://raw.githubusercontent.com/ByMykel/CSGO-API/main/public/api/en/patches.json',
    'https://raw.githubusercontent.com/ByMykel/CSGO-API/main/public/api/en/collectibles.json',
    'https://raw.githubusercontent.com/ByMykel/CSGO-API/main/public/api/en/graffiti.json',
    'https://raw.githubusercontent.com/ByMykel/CSGO-API/main/public/api/en/music_kits.json',
)
STEAM_CASE_CATALOG_URL = (
    'https://raw.githubusercontent.com/ByMykel/CSGO-API/'
    'main/public/api/en/crates.json'
)


_catalog_lock = asyncio.Lock()
_catalog_loaded_at = 0
_catalog_images = {}
_catalog_last_missing_refresh = 0.0
_case_images = {}
# Кэш изображений кейсов: обязательно объявляем до первого запроса /api/cases.
_case_catalog_loaded_at = 0
_case_catalog_images = {}
_upgrade_population_task = None
_upgrade_image_retry_at = 0

# JAKONI economy policy. Amounts are stored in cents (1 🌑 = 100 cents).
PAID_CASE_TARGET_RTP = 0.70       # целевой средний возврат платных кейсов: 70%
UPGRADE_TARGET_RTP = 0.70
UPGRADE_COMMISSION = 0.0
WITHDRAW_MIN_VALUE_CENTS = 3000
WITHDRAW_COOLDOWN_SECONDS = 24 * 60 * 60
WITHDRAW_DAILY_LIMIT = 3



# Stable free-case snapshots: populated once from the real CS2 upgrade catalogue.
_FREE_CASE_SNAPSHOT = None
_FREE_CASE_META = {}
_FREE_CASE_SNAPSHOT_LOCK = asyncio.Lock()
# Farm-case rare drop schedule is persisted per user in SQLite (not process memory).

async def ensure_free_case_catalog():
    """Build fresh free-case pools from real LIS-SKINS rows and resolve artwork.

    The previous implementation always took the first ten rows ordered by price
    and relied on a later image proxy lookup. That made the catalogue look frozen
    and left cards without artwork when a database URL was stale or empty.
    """
    global _FREE_CASE_SNAPSHOT, _FREE_CASE_META
    if _FREE_CASE_SNAPSHOT is not None:
        PROMO_FREE_CASE['items'], DAILY_FREE_CASE['items'] = _FREE_CASE_SNAPSHOT
        return
    async with _FREE_CASE_SNAPSHOT_LOCK:
        if _FREE_CASE_SNAPSHOT is not None:
            PROMO_FREE_CASE['items'], DAILY_FREE_CASE['items'] = _FREE_CASE_SNAPSHOT
            return

        async with aiosqlite.connect(DB_PATH, timeout=30) as con:
            cur = await con.execute("""
                SELECT market_hash_name, display_name, image_url, price_cents
                FROM upgrade_catalog
                WHERE price_cents BETWEEN 1000 AND 1800
                  AND market_hash_name LIKE '% | %'
                  AND market_hash_name NOT LIKE 'DOTA2::%'
                  AND market_hash_name NOT LIKE 'Sticker |%'
                  AND market_hash_name NOT LIKE 'Graffiti |%'
                  AND market_hash_name NOT LIKE 'Patch |%'
                  AND market_hash_name NOT LIKE 'StatTrak%'
                  AND market_hash_name NOT LIKE 'Souvenir%'
                ORDER BY RANDOM()
            """)
            rows = await cur.fetchall()

        clean = []
        seen = set()
        meta = {}
        wear_suffix = re.compile(r'\s+\((?:Factory New|Minimal Wear|Field-Tested|Well-Worn|Battle-Scarred)\)$', re.I)
        # Resolve only as many rows as needed. Successful images are cached under
        # /static/skins, so normal page loads never repeat external requests.
        for row in rows:
            market_name = str(row[0] or '').strip()
            if not market_name or market_name in seen:
                continue
            price = int(row[3] or 0)
            if not 1000 <= price <= 1800:
                continue
            display = str(row[1] or market_name).strip()
            display = wear_suffix.sub('', display)
            image = str(row[2] or '').strip()
            if image.startswith('/static/'):
                local_path = WEB_DIR / image.removeprefix('/static/')
                if not local_path.is_file() or local_path.stat().st_size <= 256:
                    image = ''
            if image.startswith(('https://', 'http://')):
                image = await cache_skin_image(image, market_name) or image
            if not image:
                try:
                    image = await get_catalog_image(market_name)
                except Exception as exc:
                    print(f'[JAKONI] free-case image resolve failed for {market_name}: {type(exc).__name__}')
                    image = ''
            if not image or not image.startswith(('https://', 'http://', '/static/')):
                continue
            seen.add(market_name)
            clean.append((market_name, display, image, price))
            meta[market_name] = {'display_name': display, 'image_url': image, 'price_cents': price}
            if len(clean) >= 20:
                break

        if len(clean) < 10:
            raise HTTPException(503, 'В LIS-SKINS каталоге не найдено 10 скинов 10–18 кристаллов с рабочими изображениями')

        def make_items(pool):
            return [(name, 'Skin', price, price) for name, _display, _image, price in pool]

        # Prefer separate sets for the two free cases; if the catalogue only has
        # ten usable records, both cases safely share the same verified pool.
        daily_rows = clean[:10]
        promo_rows = clean[10:20] if len(clean) >= 20 else clean[:10]
        _FREE_CASE_META = meta
        _FREE_CASE_SNAPSHOT = (make_items(promo_rows), make_items(daily_rows))
        PROMO_FREE_CASE['items'], DAILY_FREE_CASE['items'] = _FREE_CASE_SNAPSHOT
        print(f'[JAKONI] Free-case catalogue refreshed: {len(clean)} unique skins with resolved images (10–18 crystals).')


def case_item_weights(case):
    """Weights: exactly 4% probability mass on break-even/profit items,
    and 96% on ordinary items. Within each group, weights are tilted toward
    the requested mean (ordinary pool ~= 50% of case price).
    """
    items = case.get('items', [])
    if not items:
        return []
    price = int(case.get('price') or 0)
    values = [max(1.0, (int(x[2]) + int(x[3])) / 2) for x in items]
    threshold = 3000 if case.get('id') == 'daily_free' else (2500 if case.get('id') == 'promo_free' else price)
    winners = [i for i, v in enumerate(values) if v >= threshold]
    ordinary = [i for i, v in enumerate(values) if v < threshold]
    weights = [0.0] * len(items)

    def tilted(indices, target):
        if not indices:
            return {}
        vals = [values[i] for i in indices]
        lo, hi = min(vals), max(vals)
        target = min(hi, max(lo, target))
        span = max(1.0, hi - lo)
        def mean(k):
            ws = [pow(2.718281828, max(-60.0, min(60.0, -k * (v-lo) / span))) for v in vals]
            return sum(v*w for v,w in zip(vals,ws)) / (sum(ws) or 1.0)
        left,right=-30.0,30.0
        for _ in range(64):
            mid=(left+right)/2
            if mean(mid)>target:left=mid
            else:right=mid
        k=(left+right)/2
        ws=[pow(2.718281828,max(-60.0,min(60.0,-k*(v-lo)/span))) for v in vals]
        total=sum(ws) or 1.0
        return {i:w/total for i,w in zip(indices,ws)}

    if winners and ordinary:
        win=tilted(winners, max(price, sum(values[i] for i in winners)/len(winners)))
        norm=tilted(ordinary, (sum(values[i] for i in ordinary)/len(ordinary)) if case.get('id') in ('daily_free','promo_free') else price * PAID_CASE_TARGET_RTP)
        for i,p in win.items(): weights[i]=p*0.04
        for i,p in norm.items(): weights[i]=p*0.96
    elif winners:
        win=tilted(winners, max(price, sum(values[i] for i in winners)/len(winners)))
        for i,p in win.items(): weights[i]=p
    else:
        # No item reaches the opening price: 4% break-even drops are
        # mathematically impossible for this case; all probability stays ordinary.
        norm=tilted(ordinary, (sum(values[i] for i in ordinary)/len(ordinary)) if case.get('id') in ('daily_free','promo_free') else price * PAID_CASE_TARGET_RTP)
        for i,p in norm.items(): weights[i]=p
    return weights


def case_item_chances(case):
    weights = case_item_weights(case)
    total = sum(weights) or 1
    return [w * 100 / total for w in weights]

def normalize_item_name(name):
    name = str(name or '').strip()
    name = name.replace('Pandora’s Box', "Pandora's Box")
    name = re.sub(r'\s+', ' ', name)
    return name.casefold()


def normalize_skin_image_name(name):
    """Normalize decorative prefixes without changing economy/catalog keys."""
    value = str(name or '').strip().replace('Pandora’s Box', "Pandora's Box")
    value = re.sub(r'^(?:★|☆)\s*', '', value)
    value = re.sub(r'\s+', ' ', value)
    value = re.sub(r'StatTrak(?:™|\u2122)?', 'StatTrak', value, flags=re.IGNORECASE)
    value = re.sub(r'\s+', ' ', value).strip()
    return value.casefold()


async def cache_skin_image(url, name='skin'):
    """Download remote CS2 artwork once and serve it from this Mini App.

    This avoids Telegram WebView/CDN hotlink failures. A failed download keeps the
    original HTTPS URL as a fallback; successful images are cached under /static/skins.
    """
    url = str(url or '').strip()
    if not url:
        return ''
    if url.startswith('/static/skins/'):
        local_path = _skin_image_file_from_url(url)
        return url if local_path and local_path.is_file() and local_path.stat().st_size > 256 else ''
    if url.startswith('/static/'):
        local_path = WEB_DIR / url.removeprefix('/static/')
        return url if local_path.is_file() else ''
    if not url.startswith(('https://', 'http://')):
        return ''
    key = hashlib.sha256(url.encode('utf-8')).hexdigest()
    suffix = '.webp'
    target = next((SKIN_IMAGE_DIR / (key + ext) for ext in ('.webp','.png','.jpg') if (SKIN_IMAGE_DIR / (key + ext)).is_file() and (SKIN_IMAGE_DIR / (key + ext)).stat().st_size > 256), None)
    if target:
        return f'/static/skins/{target.name}'
    lock = _skin_image_locks.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _skin_image_locks[key] = lock
    _skin_image_locks.move_to_end(key)
    while len(_skin_image_locks) > _SKIN_IMAGE_LOCK_LIMIT:
        old_key, old_lock = next(iter(_skin_image_locks.items()))
        if old_lock.locked():
            _skin_image_locks.move_to_end(old_key)
            if all(item.locked() for item in _skin_image_locks.values()):
                break
        else:
            _skin_image_locks.popitem(last=False)
    async with _skin_image_download_semaphore, lock:
        target = next((SKIN_IMAGE_DIR / (key + ext) for ext in ('.webp','.png','.jpg') if (SKIN_IMAGE_DIR / (key + ext)).is_file() and (SKIN_IMAGE_DIR / (key + ext)).stat().st_size > 256), None)
        if target:
            return f'/static/skins/{target.name}'
        timeout = aiohttp.ClientTimeout(total=18, connect=6, sock_read=12)
        last_error = ''
        for attempt in range(3):
            try:
                async with aiohttp.ClientSession(timeout=timeout, headers={
                    'User-Agent':'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/124 Safari/537.36 JAKONI-UP/5.0',
                    'Accept':'image/avif,image/webp,image/apng,image/png,image/jpeg,image/*,*/*;q=0.8',
                    'Referer':'https://steamcommunity.com/'
                }) as session:
                    async with session.get(url, allow_redirects=True) as resp:
                        if resp.status != 200:
                            last_error = f'HTTP {resp.status}'
                        else:
                            content_type = (resp.headers.get('Content-Type') or '').lower()
                            body = await resp.read()
                            # Reject HTML challenge pages and truncated/empty payloads.
                            if not content_type.startswith('image/') or len(body) < 256 or len(body) > 5 * 1024 * 1024:
                                last_error = 'invalid image response'
                            else:
                                ext = '.png' if 'png' in content_type else ('.jpg' if 'jpeg' in content_type or 'jpg' in content_type else '.webp')
                                target = SKIN_IMAGE_DIR / (key + ext)
                                tmp = target.with_suffix(target.suffix + '.tmp')
                                tmp.write_bytes(body)
                                tmp.replace(target)
                                return f'/static/skins/{target.name}'
            except Exception as exc:
                last_error = type(exc).__name__
            if attempt < 2:
                await asyncio.sleep(0.25 * (attempt + 1))
        print(f'[JAKONI] image cache failed for {name}: {last_error}')
        return url


def market_hash_name(name, kind):
    clean = name.replace('Pandora’s Box', "Pandora's Box")
    # The display label in this case differs from the canonical Steam name.
    clean = re.sub(r'^M4A1-S\s*\|\s*Wash Me Please$', 'M4A1-S | Wash me plz', clean, flags=re.IGNORECASE)
    if re.search(r'\s+\((Factory New|Minimal Wear|Field-Tested|Well-Worn|Battle-Scarred)\)$', clean, re.I):
        return clean
    # Stickers and graffiti do not have weapon-wear suffixes in Steam market names.
    if str(kind or '').lower() in ('sticker', 'graffiti', 'agents', 'agent', 'patches', 'collectibles'):
        return clean

    clean = re.sub(
        r' Doppler (?:Ruby|Sapphire|Emerald)$',
        ' Doppler',
        clean
    )

    special = (
        'Doppler',
        'Fade',
        'Blaze',
        'Marble Fade',
        'Tiger Tooth',
        'Sapphire',
        'Emerald',
        'Gamma Doppler',
        'Lore'
    )

    wear = (
        'Factory New'
        if any(x in clean for x in special)
        else 'Field-Tested'
    )

    return f'{clean} ({wear})'


def fallback_value(item):
    name, kind, lo, hi = item
    if int(lo) == int(hi):
        return int(lo)
    return max(1, int(lo + (hi - lo) * 0.35))


def pick_item(case, previous_name=None, exclude_names=None, force_name=None):
    weights = case_item_weights(case)
    exclude_names = set(exclude_names or [])
    if force_name:
        forced = next((x for x in case.get('items', []) if x[0] == force_name), None)
        if forced is not None:
            item = forced
        else:
            item = None
    else:
        item = None
    if item is None and exclude_names:
        weights = [0.0 if x[0] in exclude_names else w for x, w in zip(case['items'], weights)]
        total = sum(weights) or 1.0
        weights = [w / total for w in weights]
    # Для фарм-кейса не повторяем обычный скин подряд: суммарный шанс
    # дорогого дропа (4%) и обычного пула (96%) остаётся неизменным.
    if case.get('id') == 'farm' and previous_name:
        previous_index = next((i for i,x in enumerate(case['items']) if x[0] == previous_name), None)
        if previous_index is not None and weights[previous_index] > 0:
            values = [(int(x[2])+int(x[3]))/2 for x in case['items']]
            if values[previous_index] < int(case.get('price') or 0):
                weights[previous_index] = 0.0
                total_weight = sum(weights) or 1.0
                weights = [w/total_weight for w in weights]
    if item is None:
        item = random.choices(case['items'], weights=weights, k=1)[0]

    name, kind, lo, hi = item

    floor = max(case['lo'], lo)
    ceiling = min(case['hi'], hi)

    value = random.randint(
        floor,
        max(floor, ceiling)
    )

    return {
        'name': name,
        'kind': kind,
        'value': value,
        'image': ''
    }


async def _iter_json_array_objects(response):
    """Incrementally decode a top-level JSON array without retaining the 34 MB feed."""
    decoder = json.JSONDecoder()
    buffer = ''
    utf8_decoder = codecs.getincrementaldecoder('utf-8')('strict')
    position = 0
    started = False
    async for chunk in response.content.iter_chunked(256 * 1024):
        buffer += utf8_decoder.decode(chunk)
        while True:
            while position < len(buffer) and (buffer[position].isspace() or buffer[position] == ','):
                position += 1
            if not started:
                if position >= len(buffer):
                    break
                if buffer[position] != '[':
                    raise ValueError('CS2 image feed is not a JSON array')
                position += 1
                started = True
                continue
            if position >= len(buffer):
                break
            if buffer[position] == ']':
                return
            try:
                item, next_position = decoder.raw_decode(buffer, position)
            except json.JSONDecodeError:
                break
            position = next_position
            yield item
        if position:
            buffer = buffer[position:]
            position = 0
    buffer += utf8_decoder.decode(b'', final=True)
    # Parse a final object if the response ended immediately after its bytes.
    tail = buffer[position:].strip()
    if tail and tail not in (']', '[]'):
        if tail.endswith(','):
            tail = tail[:-1]
        if tail.startswith('['):
            tail = tail[1:].strip()
        if tail.endswith(']'):
            tail = tail[:-1].strip()
        if tail:
            try:
                yield json.loads(tail)
            except Exception:
                raise ValueError('Truncated JSON in CS2 image feed')


async def load_image_catalog(force=False):
    """Load one exact-name image index and persist its compact form on Railway Volume.

    Source of truth is ByMykel's ungrouped CS2 feed: one row per market listing
    variant. LIS-SKINS export images already stored in upgrade_catalog are used
    only as a secondary source for names absent from that canonical feed.
    No fuzzy name matching and no per-skin Steam search are performed.
    """
    global _catalog_loaded_at, _catalog_images
    now = time.time()
    if not force and _catalog_loaded_at and now - _catalog_loaded_at < (IMAGE_CACHE_TTL if _catalog_images else IMAGE_CATALOG_FAILURE_RETRY):
        return _catalog_images

    async with _catalog_lock:
        now = time.time()
        if not force and _catalog_loaded_at and now - _catalog_loaded_at < (IMAGE_CACHE_TTL if _catalog_images else IMAGE_CATALOG_FAILURE_RETRY):
            return _catalog_images

        # A compact index on the persistent Volume avoids downloading/parsing the
        # large source file after every Railway restart.
        try:
            if not force and SKIN_CATALOG_INDEX_PATH.is_file():
                age = now - SKIN_CATALOG_INDEX_PATH.stat().st_mtime
                if age < IMAGE_CACHE_TTL:
                    with SKIN_CATALOG_INDEX_PATH.open('r', encoding='utf-8') as fp:
                        cached = json.load(fp)
                    if isinstance(cached, dict) and len(cached) > 1000:
                        _catalog_images = {str(k): str(v) for k, v in cached.items() if isinstance(k, str) and isinstance(v, str) and v}
                        _catalog_loaded_at = now
                        print(f'[JAKONI_SKIN_CATALOG_CACHE] loaded={len(_catalog_images)} age_seconds={int(age)} path={SKIN_CATALOG_INDEX_PATH}')
                        return _catalog_images
        except Exception as exc:
            print(f'[JAKONI_SKIN_CATALOG_CACHE_INVALID] {type(exc).__name__}: {exc}')

        images = {}
        feed_rows = 0
        exact_images = 0
        timeout = aiohttp.ClientTimeout(total=180, connect=15, sock_read=45)
        headers = {'User-Agent': 'JAKONI-UP/11.0 skin-catalog-sync', 'Accept': 'application/json'}
        last_error = ''
        for feed_url in SKIN_IMAGE_FEED_URLS:
            try:
                async with aiohttp.ClientSession(timeout=timeout, headers=headers) as session:
                    async with session.get(feed_url) as response:
                        if response.status != 200:
                            last_error = f'HTTP {response.status} from {feed_url}'
                            continue
                        async for item in _iter_json_array_objects(response):
                            if not isinstance(item, dict):
                                continue
                            feed_rows += 1
                            market_name = str(item.get('market_hash_name') or item.get('name') or '').strip()
                            image_url = str(item.get('image') or '').strip()
                            if not market_name or not image_url.startswith('https://'):
                                continue
                            key = normalize_skin_image_name(market_name)
                            if key and key not in images:
                                images[key] = image_url
                                exact_images += 1
                # Continue through all category feeds: stickers and agents are
                # separate datasets, not part of skins_not_grouped.json.
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                last_error = f'{type(exc).__name__}: {exc}'
                print(f'[JAKONI_SKIN_FEED_ERROR] source={feed_url} error={last_error}')

        # LIS-SKINS export images already saved in upgrade_catalog are secondary
        # exact-name entries. They are still useful if the public CS2 feed is down.
        try:
            async with aiosqlite.connect(DB_PATH, timeout=20) as con:
                cur = await con.execute("""
                    SELECT market_hash_name, display_name, image_url
                    FROM upgrade_catalog
                    WHERE TRIM(COALESCE(image_url,''))<>''
                """)
                async for market_name, display_name, image_url in cur:
                    value = str(image_url or '').strip()
                    if not value.startswith('https://'):
                        continue
                    for candidate in (market_name, display_name):
                        key = normalize_skin_image_name(candidate)
                        if key:
                            images.setdefault(key, value)
        except Exception as exc:
            print(f'[JAKONI_LIS_IMAGE_INDEX] {type(exc).__name__}: {exc}')

        if not images:
            _catalog_images = {}
            _catalog_loaded_at = time.time()
            print(f'[JAKONI_SKIN_FEED_EMPTY] rows={feed_rows} error={last_error or "no valid image rows"}; retry_in={IMAGE_CATALOG_FAILURE_RETRY}s')
        else:
            try:
                SKIN_CATALOG_INDEX_PATH.parent.mkdir(parents=True, exist_ok=True)
                tmp_path = SKIN_CATALOG_INDEX_PATH.with_suffix('.tmp')
                with tmp_path.open('w', encoding='utf-8') as fp:
                    json.dump(images, fp, ensure_ascii=False, separators=(',', ':'))
                tmp_path.replace(SKIN_CATALOG_INDEX_PATH)
            except Exception as exc:
                print(f'[JAKONI_SKIN_CATALOG_CACHE_WRITE] {type(exc).__name__}: {exc}')

            _catalog_images = images
            _catalog_loaded_at = time.time()
            print(f'[JAKONI_SKIN_CATALOG_READY] feed_rows={feed_rows} exact_images={exact_images} total_keys={len(images)} index={SKIN_CATALOG_INDEX_PATH} volume={bool(_VOLUME_MOUNT_PATH)}')
        return _catalog_images


async def load_case_image_catalog(force=False):
    global _case_catalog_loaded_at
    global _case_catalog_images
    now = time.time()
    if not force and _case_catalog_images and now - _case_catalog_loaded_at < IMAGE_CACHE_TTL:
        return _case_catalog_images
    try:
        timeout = aiohttp.ClientTimeout(total=25)
        async with aiohttp.ClientSession(timeout=timeout, headers={'User-Agent': 'JAKONI-STARS/1.0'}) as session:
            async with session.get(STEAM_CASE_CATALOG_URL) as resp:
                if resp.status != 200:
                    return _case_catalog_images
                data = await resp.json(content_type=None)
        images = {}
        if isinstance(data, list):
            for item in data:
                if not isinstance(item, dict):
                    continue
                name = str(item.get('name') or item.get('market_hash_name') or '').strip()
                image = str(item.get('image') or item.get('image_url') or '').strip()
                if name and image:
                    images[normalize_item_name(name)] = image
        if images:
            _case_catalog_images = images
            _case_catalog_loaded_at = time.time()
    except Exception:
        pass
    return _case_catalog_images


async def get_case_image(case_name):
    images = await load_case_image_catalog()
    wanted = normalize_item_name(case_name)
    if wanted in images:
        return await cache_skin_image(images[wanted], case_name)
    aliases = {
        'ПЕРВЫЙ ДРОП': 'CS:GO Weapon Case',
        'БРОНЗОВЫЙ РЕЙД': 'Prisma Case',
        'СЕРЕБРЯНЫЙ АРСЕНАЛ': 'Spectrum 2 Case',
        'ЗОЛОТОЙ СЕЙФ': 'Dreams & Nightmares Case',
        'ПЛАТИНОВЫЙ КОНТРАКТ': 'Fracture Case',
        'АЛМАЗНЫЙ УРОВЕНЬ': 'Gamma Case',
        'ЭЛИТНЫЙ ЛУТ': 'Operation Breakout Weapon Case',
        'ДЖЕКПОТ 777': 'Chroma Case',
        'БЕСПЛАТНЫЙ ПРОМО-КЕЙС': 'Operation Broken Fang Case',
    }
    alias = aliases.get(str(case_name))
    if alias and normalize_item_name(alias) in images:
        return await cache_skin_image(images[normalize_item_name(alias)], alias)
    if alias:
        try:
            hash_name = f'{alias}'
            timeout = aiohttp.ClientTimeout(total=12)
            async with aiohttp.ClientSession(timeout=timeout, headers={'User-Agent': 'Mozilla/5.0'}) as session:
                image = await fetch_steam_case_image(session, hash_name)
            if image:
                return await cache_skin_image(image, alias)
        except Exception:
            pass
    return ''


async def fetch_steam_case_image(session, hash_name, app_id=STEAM_APP_ID):
    # Steam Market search first tries the exact hash, then the same exact finish
    # without wear. Wear variants share the same artwork; StatTrak/Souvenir and
    # different finishes are never substituted.
    def without_wear(value):
        return re.sub(r"\s+\((?:Factory New|Minimal Wear|Field-Tested|Well-Worn|Battle-Scarred)\)$", "", normalize_item_name(value), flags=re.I)

    wanted = normalize_item_name(hash_name)
    wanted_base = without_wear(hash_name)
    queries = [str(hash_name)]
    if wanted_base and wanted_base != wanted:
        queries.append(re.sub(r"\s+\((?:Factory New|Minimal Wear|Field-Tested|Well-Worn|Battle-Scarred)\)$", "", str(hash_name), flags=re.I))

    for query in queries:
        try:
            search_url = 'https://steamcommunity.com/market/search/render/'
            params = {
                'query': query, 'start': '0', 'count': '30',
                'search_descriptions': '0', 'sort_column': 'popular',
                'sort_dir': 'desc', 'appid': str(int(app_id)),
                'norender': '1'
            }
            async with session.get(
                search_url, params=params,
                headers={'User-Agent': 'Mozilla/5.0', 'Accept': 'application/json'},
                timeout=aiohttp.ClientTimeout(total=12)
            ) as resp:
                if resp.status != 200:
                    continue
                payload = await resp.json(content_type=None)
            results = payload.get('results') or [] if isinstance(payload, dict) else []
            chosen = None
            for result in results:
                result_name = result.get('hash_name') or result.get('name') or ''
                if normalize_item_name(result_name) == wanted:
                    chosen = result
                    break
            if not chosen:
                for result in results:
                    result_name = result.get('hash_name') or result.get('name') or ''
                    if wanted_base and without_wear(result_name) == wanted_base:
                        chosen = result
                        break
            if chosen:
                desc = chosen.get('asset_description') or {}
                icon = desc.get('icon_url') or chosen.get('icon_url') or ''
                if not icon:
                    assets = chosen.get('assets') or {}
                    app_assets = assets.get(str(int(app_id))) or assets.get(int(app_id)) or {}
                    for context in app_assets.values() if isinstance(app_assets, dict) else []:
                        if isinstance(context, dict):
                            for asset in context.values():
                                if isinstance(asset, dict):
                                    icon = (asset.get('description') or {}).get('icon_url', '')
                                    if icon:
                                        break
                        if icon:
                            break
                if icon:
                    return 'https://community.cloudflare.steamstatic.com/economy/image/' + icon.lstrip('/')
        except asyncio.CancelledError:
            raise
        except Exception:
            continue

    # Last fallback: exact Steam listing page for the requested market hash.
    url = f'https://steamcommunity.com/market/listings/{int(app_id)}/{quote(hash_name, safe="")}'
    try:
        async with session.get(url, headers={'User-Agent': 'Mozilla/5.0', 'Accept-Language': 'en-US,en;q=0.9'}, timeout=aiohttp.ClientTimeout(total=12)) as resp:
            if resp.status != 200:
                return ''
            page = await resp.text(errors='ignore')
            match = re.search(r'<meta[^>]+property=["\']og:image["\'][^>]+content=["\']([^"\']+)', page, re.I)
            if not match:
                match = re.search(r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+property=["\']og:image', page, re.I)
            return match.group(1).replace('&amp;', '&') if match else ''
    except asyncio.CancelledError:
        raise
    except Exception:
        return ''


async def get_catalog_image(hash_name):
    """Resolve one exact market_hash_name through the unified catalog and Volume cache."""
    raw_name = re.sub(r'\s+', ' ', str(hash_name or '').strip())
    if not raw_name:
        return ''

    # Existing local cache is trusted only if the physical file is present on
    # the configured image directory (normally the Railway Volume).
    try:
        async with aiosqlite.connect(DB_PATH, timeout=15) as con:
            cur = await con.execute(
                'SELECT image_url FROM upgrade_catalog WHERE market_hash_name=? LIMIT 1',
                (raw_name,)
            )
            row = await cur.fetchone()
        stored = str(row[0] or '').strip() if row else ''
        if stored.startswith('/static/skins/'):
            local_path = _skin_image_file_from_url(stored)
            if local_path and local_path.is_file() and local_path.stat().st_size > 256:
                return stored
        elif stored.startswith('/static/'):
            local_path = (WEB_DIR / stored.removeprefix('/static/')).resolve()
            if local_path.is_relative_to(WEB_DIR.resolve()) and local_path.is_file() and local_path.stat().st_size > 256:
                return stored
        elif stored.startswith('https://'):
            local = await cache_skin_image(stored, raw_name)
            if local.startswith('/static/'):
                return local
    except Exception as exc:
        print(f'[JAKONI_IMAGE_DB_LOOKUP] name={raw_name[:90]} error={type(exc).__name__}')

    images = await load_image_catalog()
    image_key = normalize_skin_image_name(raw_name)
    image_url = images.get(image_key, '')
    # Known legacy/display-name variants. Resolve only explicit aliases; never
    # substitute an unrelated item or a fuzzy first search result.
    alias_source = re.sub(
        r'\s+\((?:Factory New|Minimal Wear|Field-Tested|Well-Worn|Battle-Scarred)\)$',
        '', raw_name, flags=re.IGNORECASE
    )
    alias_key = normalize_skin_image_name(alias_source)
    explicit_aliases = {
        normalize_skin_image_name('Desert Eagle | Cobalt Rust'): 'Desert Eagle | Cobalt Disruption',
        normalize_skin_image_name('Desert Eagle | Cobalt Rush'): 'Desert Eagle | Cobalt Disruption',
        normalize_skin_image_name('Glock-18 | Gold Tooth'): 'Glock-18 | Gold Toof',
        normalize_skin_image_name('M4A1-S | Wash Me Please'): 'M4A1-S | Wash me plz',
    }
    alias_target = explicit_aliases.get(alias_key)
    if not image_url and alias_target:
        wear_match = re.search(
            r'\s+\((Factory New|Minimal Wear|Field-Tested|Well-Worn|Battle-Scarred)\)$',
            raw_name, flags=re.IGNORECASE
        )
        candidate = alias_target + (f' ({wear_match.group(1)})' if wear_match else '')
        image_url = images.get(normalize_skin_image_name(candidate), '') or images.get(normalize_skin_image_name(alias_target), '')

    # A cached catalogue can be valid but incomplete after an upstream feed
    # update. Refresh it once per process window when a requested exact item is
    # missing; this is shared across all case cards and avoids 26 independent
    # full-feed downloads.
    global _catalog_last_missing_refresh
    if not image_url and images and time.time() - _catalog_last_missing_refresh > 1800:
        _catalog_last_missing_refresh = time.time()
        refreshed = await load_image_catalog(force=True)
        image_url = refreshed.get(image_key, '')

    # The ByMykel skin feed does not contain every marketable item (notably
    # stickers and some newer/renamed finishes). Resolve the *exact* Steam
    # market hash as a second authoritative source instead of guessing a
    # similar wear/StatTrak/Souvenir image. Steam's search/render endpoint is
    # exact-filtered inside fetch_steam_case_image; no first-result fallback.
    if not image_url:
        try:
            timeout = aiohttp.ClientTimeout(total=18, connect=6, sock_read=12)
            async with aiohttp.ClientSession(timeout=timeout, headers={
                'User-Agent': 'Mozilla/5.0 JAKONI-UP/18.0 skin-image-resolver',
                'Accept': 'application/json,text/html,*/*'
            }) as session:
                image_url = await fetch_steam_case_image(session, raw_name, app_id=STEAM_APP_ID)
            if image_url:
                # Persist the exact Steam result in the same compact index used
                # by the main feed. This also covers case-only items absent from
                # upgrade_catalog (for example stickers).
                key = normalize_skin_image_name(raw_name)
                if key:
                    _catalog_images[key] = image_url
                    try:
                        SKIN_CATALOG_INDEX_PATH.parent.mkdir(parents=True, exist_ok=True)
                        tmp_path = SKIN_CATALOG_INDEX_PATH.with_suffix('.tmp')
                        with tmp_path.open('w', encoding='utf-8') as fp:
                            json.dump(_catalog_images, fp, ensure_ascii=False, separators=(',', ':'))
                        tmp_path.replace(SKIN_CATALOG_INDEX_PATH)
                    except Exception as cache_exc:
                        print(f'[JAKONI_IMAGE_STEAM_INDEX_WRITE] {type(cache_exc).__name__}: {cache_exc}')
                print(f'[JAKONI_IMAGE_STEAM_EXACT] name={raw_name!r}')
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            print(f'[JAKONI_IMAGE_STEAM_ERROR] name={raw_name[:100]!r} error={type(exc).__name__}: {exc}')

    if not image_url:
        print(f'[JAKONI_IMAGE_NOT_FOUND] name={raw_name!r} normalized={normalize_skin_image_name(raw_name)!r} catalog_keys={len(_catalog_images)} refreshed={bool(_catalog_images)}; check exact market_hash_name / upstream Steam availability')
        return ''

    local = await cache_skin_image(image_url, raw_name)
    resolved = local or image_url
    if resolved.startswith(('/static/', 'https://')):
        try:
            async with aiosqlite.connect(DB_PATH, timeout=15) as con:
                await con.execute(
                    'UPDATE upgrade_catalog SET image_url=? WHERE market_hash_name=?',
                    (resolved, raw_name)
                )
                await con.commit()
        except Exception:
            pass
    return resolved


# =========================================================
# TELEGRAM AUTH
# =========================================================

def verify_init_data(init_data: str):
    if not BOT_TOKEN or not init_data:
        raise HTTPException(
            401,
            'Открой JAKONI из Telegram'
        )

    data = dict(
        parse_qsl(
            init_data,
            keep_blank_values=True
        )
    )

    received = data.pop('hash', None)

    if not received:
        raise HTTPException(
            401,
            'Некорректная Telegram-сессия'
        )

    check = '\n'.join(
        f'{k}={v}'
        for k, v in sorted(data.items())
    )

    secret = hmac.new(
        b'WebAppData',
        BOT_TOKEN.encode(),
        hashlib.sha256
    ).digest()

    calculated = hmac.new(
        secret,
        check.encode(),
        hashlib.sha256
    ).hexdigest()

    if not hmac.compare_digest(calculated, received):
        raise HTTPException(
            401,
            'Проверка Telegram не пройдена'
        )

    try:
        auth = int(data.get('auth_date', '0'))
        user = json.loads(data.get('user', '{}'))

    except Exception:
        raise HTTPException(
            401,
            'Повреждённые данные Telegram'
        )

    if (
        not auth
        or auth > time.time() + 60
        or time.time() - auth > 86400
    ):
        raise HTTPException(
            401,
            'Сессия устарела. Перезапусти Mini App.'
        )

    if not user.get('id'):
        raise HTTPException(
            401,
            'Пользователь Telegram не найден'
        )

    return user


async def authorized_user(
    x_telegram_init_data: str = Header(default='')
):
    user = verify_init_data(x_telegram_init_data)
    uid = int(user.get('id', 0) or 0)
    # Блокировка применяется только после ручного решения администратора.
    # Администраторы всегда сохраняют доступ к панели проверки.
    if uid not in ADMIN_IDS:
        try:
            async with aiosqlite.connect(DB_PATH, timeout=30) as con:
                cur = await con.execute(
                    'SELECT status, reason FROM app_account_security WHERE user_id=?',
                    (uid,)
                )
                security = await cur.fetchone()
            if security and security[0] == 'blocked':
                raise HTTPException(403, security[1] or 'Доступ к аккаунту ограничен. Обратитесь в поддержку.')
        except HTTPException:
            raise
        except Exception:
            # Не ломаем вход при временной ошибке чтения таблицы безопасности.
            pass
    return user


# =========================================================
# DATABASE STARTUP
# =========================================================


# =========================================================
# CASE BUILDER — persistent custom cases and complete CS2 item catalogue
# =========================================================
_CASE_BUILDER_CATALOG_CACHE = {}
_CASE_BUILDER_CATALOG_AT = 0.0
_CASE_BUILDER_CATALOG_LOCK = asyncio.Lock()

async def ensure_case_builder_schema():
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        await con.execute("""CREATE TABLE IF NOT EXISTS custom_cases (
            id TEXT PRIMARY KEY, payload TEXT NOT NULL, created_at REAL NOT NULL,
            updated_at REAL NOT NULL)""")
        await con.commit()

async def load_custom_cases():
    """Restore built-in defaults, apply persisted edits, then append custom cases."""
    await ensure_case_builder_schema()
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        cur = await con.execute("SELECT payload FROM custom_cases ORDER BY created_at ASC")
        rows = await cur.fetchall()
    saved = []
    for (raw,) in rows:
        try:
            item = json.loads(raw)
            if isinstance(item, dict) and item.get('id'):
                saved.append(item)
        except Exception:
            continue
    global CASES
    CASES[:] = copy.deepcopy(_CASES_BASELINE)
    builtins = {c['id']:c for c in CASES}
    custom = []
    for item in saved:
        if item['id'] in builtins:
            builtins[item['id']].update(item)
        elif str(item['id']).startswith('custom_'):
            custom.append(item)
    CASES.extend(custom)
    return custom

@app.get('/api/admin/case-builder/catalog')
async def admin_case_builder_catalog(category: str = 'all', q: str = '', limit: int = 250, user=Depends(authorized_user)):
    require_admin(user)
    global _CASE_BUILDER_CATALOG_CACHE, _CASE_BUILDER_CATALOG_AT
    now = time.time()
    if not _CASE_BUILDER_CATALOG_CACHE or now - _CASE_BUILDER_CATALOG_AT > IMAGE_CACHE_TTL:
        async with _CASE_BUILDER_CATALOG_LOCK:
            if not _CASE_BUILDER_CATALOG_CACHE or time.time() - _CASE_BUILDER_CATALOG_AT > IMAGE_CACHE_TTL:
                feeds = {
                    'skins': 'skins.json', 'stickers': 'stickers.json', 'agents': 'agents.json',
                    'knives_gloves': 'skins.json', 'patches': 'patches.json',
                    'collectibles': 'collectibles.json'
                }
                merged = {}
                timeout = aiohttp.ClientTimeout(total=90, connect=12, sock_read=30)
                async with aiohttp.ClientSession(timeout=timeout, headers={'User-Agent':'JAKONI-UP/CaseBuilder'}) as session:
                    for cat, filename in feeds.items():
                        if cat in ('skins','knives_gloves') and filename == 'skins.json' and 'skins' in merged:
                            continue
                        url = f'https://raw.githubusercontent.com/ByMykel/CSGO-API/main/public/api/en/{filename}'
                        try:
                            async with session.get(url) as resp:
                                if resp.status != 200: continue
                                payload = await resp.json(content_type=None)
                            if not isinstance(payload, list): continue
                            for row in payload:
                                if not isinstance(row, dict): continue
                                name = str(row.get('market_hash_name') or row.get('name') or '').strip()
                                image = str(row.get('image') or '').strip()
                                if not name or not image.startswith('https://'): continue
                                rarity = row.get('rarity') or {}
                                if isinstance(rarity, dict): rarity = rarity.get('name','')
                                kind = cat
                                if cat == 'skins':
                                    weapon = row.get('weapon') or {}
                                    wname = str(weapon.get('name') if isinstance(weapon,dict) else weapon)
                                    if 'knife' in wname.lower() or 'glove' in wname.lower(): kind='knives_gloves'
                                    else: kind='skins'
                                merged.setdefault(kind, []).append({
                                    'id':str(row.get('id') or normalize_skin_image_name(name)),
                                    'name':name, 'image':image, 'rarity':str(rarity or ''),
                                    'kind':kind
                                })
                        except Exception as exc:
                            print(f'[CASE_BUILDER_CATALOG] {filename}: {type(exc).__name__}: {exc}')
                for key in ('skins','knives_gloves','stickers','agents','patches','collectibles'):
                    merged.setdefault(key, [])
                _CASE_BUILDER_CATALOG_CACHE = merged
                _CASE_BUILDER_CATALOG_AT = time.time()
                # Populate shared image map so selected agents/stickers resolve
                # identically in case detail, roulette and drop feed.
                for records in merged.values():
                    for row in records:
                        k = normalize_skin_image_name(row['name'])
                        if k: _catalog_images[k] = row['image']
    allowed = {'all':None,'skins':'skins','knives_gloves':'knives_gloves','stickers':'stickers','agents':'agents','patches':'patches','collectibles':'collectibles'}
    selected = allowed.get(category, None)
    records = []
    for key, items in _CASE_BUILDER_CATALOG_CACHE.items():
        if selected and key != selected: continue
        records.extend(items)
    query = normalize_skin_image_name(q)
    if query:
        records = [x for x in records if query in normalize_skin_image_name(x['name'])]
    records.sort(key=lambda x:x['name'].casefold())
    limit = max(1,min(500,int(limit or 250)))
    return {'items':records[:limit], 'total':len(records), 'categories':{k:len(v) for k,v in _CASE_BUILDER_CATALOG_CACHE.items()}}

@app.get('/api/admin/case-builder/cases')
async def admin_case_builder_cases(user=Depends(authorized_user)):
    require_admin(user)
    custom = await load_custom_cases()
    builtins = [dict(c, builtin=True) for c in CASES if not str(c.get('id','')).startswith('custom_')]
    return {'cases':builtins + [dict(c, builtin=False) for c in custom]}

@app.post('/api/admin/case-builder/cases')
async def admin_case_builder_save(payload: dict, user=Depends(authorized_user)):
    require_admin(user)
    await ensure_case_builder_schema()
    case_id = str(payload.get('id') or '').strip()
    if not case_id:
        case_id = 'custom_' + secrets.token_hex(6)
    builtin_ids = {str(c.get('id')) for c in _CASES_BASELINE}
    if case_id not in builtin_ids and not re.fullmatch(r'custom_[a-f0-9]{6,24}',case_id):
        raise HTTPException(400,'Некорректный ID кейса')
    name = re.sub(r'\s+',' ',str(payload.get('name') or '').strip())[:64]
    if not name: raise HTTPException(400,'Укажи название кейса')
    try:
        price = int(payload.get('price_cents',0))
    except Exception: raise HTTPException(400,'Некорректная цена')
    if not 0 <= price <= 100000000: raise HTTPException(400,'Цена вне допустимого диапазона')
    incoming = payload.get('items')
    if not isinstance(incoming,list) or not incoming: raise HTTPException(400,'Добавь хотя бы один предмет')
    items=[]
    for row in incoming[:300]:
        if not isinstance(row,dict): continue
        item_name=str(row.get('name') or '').strip()[:180]
        kind=str(row.get('kind') or 'Other')[:32]
        value=int(row.get('value_cents') or 0)
        if not item_name or value < 0: continue
        # The catalog item ID/name is retained exactly; this is also the resolver key.
        items.append((item_name,kind,value,value))
    if not items: raise HTTPException(400,'Нет корректных предметов')
    cover = str(payload.get('case_image_url') or '').strip()[:1000]
    if cover and not (cover.startswith('https://') or cover.startswith('/static/')):
        raise HTTPException(400,'Обложка должна быть HTTPS-ссылкой или локальным файлом')
    previous = next((c for c in _CASES_BASELINE if c['id']==case_id), {})
    try: display_order = max(1, min(999, int(payload.get('display_order', previous.get('display_order', 999)))))
    except Exception: display_order = int(previous.get('display_order', 999) or 999)
    border_style = str(payload.get('border_style', previous.get('border_style', 'purple')))
    if border_style not in ('none','purple','red','green','orange','blue'): border_style = 'purple'
    case = {'id':case_id,'name':name.upper(),'emoji':str(payload.get('emoji') or previous.get('emoji') or '🎁'),
            'case_market_name':str(previous.get('case_market_name') or ''),
            'case_image_url':cover or previous.get('case_image_url',''),
            'price':price,'lo':min(x[2] for x in items),
            'hi':max(x[3] for x in items),'color':str(payload.get('color') or previous.get('color') or '#8065ff')[:16],
            'display_order':display_order, 'is_hit':bool(payload.get('is_hit', previous.get('is_hit', False))),
            'border_style':border_style,
            'items':items,'is_custom':case_id.startswith('custom_')}
    now=time.time()
    async with aiosqlite.connect(DB_PATH,timeout=30) as con:
        await con.execute('INSERT INTO custom_cases(id,payload,created_at,updated_at) VALUES(?,?,?,?) ON CONFLICT(id) DO UPDATE SET payload=excluded.payload,updated_at=excluded.updated_at',
                          (case_id,json.dumps(case,ensure_ascii=False),now,now))
        await con.commit()
    await load_custom_cases()
    return {'ok':True,'case':case}

@app.delete('/api/admin/case-builder/cases/{case_id}')
async def admin_case_builder_delete(case_id: str, user=Depends(authorized_user)):
    require_admin(user)
    if not case_id.startswith('custom_'): raise HTTPException(400,'Стандартные кейсы нельзя удалить')
    async with aiosqlite.connect(DB_PATH,timeout=30) as con:
        await con.execute('DELETE FROM custom_cases WHERE id=?',(case_id,))
        await con.commit()
    await load_custom_cases()
    return {'ok':True}

@app.post('/api/admin/case-builder/upload-cover')
async def admin_case_builder_upload_cover(payload: dict, user=Depends(authorized_user)):
    require_admin(user)
    data=str(payload.get('data') or '')
    if ',' in data: data=data.split(',',1)[1]
    try: raw=base64.b64decode(data,validate=True)
    except Exception: raise HTTPException(400,'Некорректное изображение')
    if len(raw)>5*1024*1024: raise HTTPException(413,'Максимальный размер обложки — 5 МБ')
    ext=str(payload.get('ext') or 'png').lower()
    if ext not in ('png','jpg','jpeg','webp'): raise HTTPException(400,'Формат: PNG, JPG или WEBP')
    folder=WEB_DIR/'assets'/'cases'/'custom'
    folder.mkdir(parents=True,exist_ok=True)
    filename='case-'+secrets.token_hex(8)+'.'+('jpg' if ext=='jpeg' else ext)
    (folder/filename).write_bytes(raw)
    return {'ok':True,'url':'/static/assets/cases/custom/'+filename}

@app.get('/api/admin/case-builder/image-check')
async def admin_case_builder_image_check(name: str, user=Depends(authorized_user)):
    require_admin(user)
    url=await get_catalog_image(name)
    return {'name':name,'image_url':url,'found':bool(url)}


@app.on_event('startup')
async def startup():
    WEB_DIR.mkdir(parents=True, exist_ok=True)
    await ensure_case_builder_schema()
    await load_custom_cases()
    print(f'[JAKONI_STORAGE] db_path={Path(DB_PATH).expanduser().resolve()} volume_mount={_VOLUME_MOUNT_PATH or "<not-set>"} skin_image_dir={SKIN_IMAGE_DIR.resolve()} skin_index={SKIN_CATALOG_INDEX_PATH.resolve()} writable={os.access(SKIN_IMAGE_DIR, os.W_OK)}')

    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        # WAL lets balance/profile reads continue while background catalogue,
        # crash and settlement workers write to SQLite.
        await con.execute('PRAGMA journal_mode=WAL')
        await con.execute('PRAGMA synchronous=NORMAL')
        await con.execute('PRAGMA busy_timeout=5000')

        # Не удаляем game_sessions при перезапуске: прогресс игроков должен сохраняться.

        await con.execute('''
            CREATE TABLE IF NOT EXISTS app_presence (
                user_id INTEGER PRIMARY KEY,
                last_seen REAL NOT NULL
            )
        ''')

        # Telegram profile snapshots used by the referral list. Existing users/data are preserved.
        await con.execute('''
            CREATE TABLE IF NOT EXISTS app_user_profiles (
                user_id INTEGER PRIMARY KEY,
                display_name TEXT NOT NULL DEFAULT '',
                username TEXT NOT NULL DEFAULT '',
                photo_url TEXT NOT NULL DEFAULT '',
                first_seen_at REAL NOT NULL,
                last_seen_at REAL NOT NULL
            )
        ''')

        await con.execute('''
            CREATE TABLE IF NOT EXISTS app_device_sessions (
                device_hash TEXT NOT NULL,
                user_id INTEGER NOT NULL,
                first_seen_at REAL NOT NULL,
                last_seen_at REAL NOT NULL,
                PRIMARY KEY(device_hash,user_id)
            )
        ''')
        await con.execute('''
            CREATE TABLE IF NOT EXISTS app_security_flags (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                device_hash TEXT NOT NULL,
                matched_accounts_json TEXT NOT NULL DEFAULT '[]',
                status TEXT NOT NULL DEFAULT 'review',
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                UNIQUE(user_id,device_hash)
            )
        ''')
        await con.execute('''
            CREATE TABLE IF NOT EXISTS app_account_security (
                user_id INTEGER PRIMARY KEY,
                status TEXT NOT NULL DEFAULT 'review',
                reason TEXT NOT NULL DEFAULT '',
                updated_at REAL NOT NULL,
                updated_by INTEGER NOT NULL DEFAULT 0
            )
        ''')
        await con.execute("""CREATE TABLE IF NOT EXISTS app_withdrawal_blocks (user_id INTEGER PRIMARY KEY, reason TEXT NOT NULL DEFAULT '', blocked INTEGER NOT NULL DEFAULT 1, updated_at REAL NOT NULL, updated_by INTEGER NOT NULL DEFAULT 0)""")

        await con.execute('''
            CREATE TABLE IF NOT EXISTS app_broadcasts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL,
                message_text TEXT NOT NULL,
                target TEXT NOT NULL DEFAULT 'all',
                media_type TEXT NOT NULL DEFAULT '',
                media_path TEXT NOT NULL DEFAULT '',
                media_name TEXT NOT NULL DEFAULT '',
                buttons_json TEXT NOT NULL DEFAULT '[]',
                status TEXT NOT NULL DEFAULT 'draft',
                total INTEGER NOT NULL DEFAULT 0,
                sent INTEGER NOT NULL DEFAULT 0,
                failed INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                started_at TEXT,
                finished_at TEXT,
                source_chat_id INTEGER,
                source_message_id INTEGER
            )
        ''')
        cur = await con.execute('PRAGMA table_info(app_broadcasts)')
        _broadcast_columns = {row[1] for row in await cur.fetchall()}
        if 'source_chat_id' not in _broadcast_columns:
            await con.execute('ALTER TABLE app_broadcasts ADD COLUMN source_chat_id INTEGER')
        if 'source_message_id' not in _broadcast_columns:
            await con.execute('ALTER TABLE app_broadcasts ADD COLUMN source_message_id INTEGER')
        await con.execute('''
            CREATE TABLE IF NOT EXISTS app_broadcast_recipients (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                broadcast_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                error TEXT NOT NULL DEFAULT '',
                sent_at TEXT,
                UNIQUE(broadcast_id,user_id)
            )
        ''')
        # Если процесс перезапустился во время отправки, рассылку можно продолжить из админки.
        await con.execute("UPDATE app_broadcasts SET status='paused' WHERE status='sending'")

        await con.execute('''
            CREATE TABLE IF NOT EXISTS drop_feed (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                display_name TEXT NOT NULL,
                item_name TEXT NOT NULL,
                item_value INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        ''')

        # Безопасная миграция: только добавляем колонку.
        cur = await con.execute(
            'PRAGMA table_info(drop_feed)'
        )

        columns = {
            row[1]
            for row in await cur.fetchall()
        }

        if 'item_image' not in columns:
            await con.execute(
                '''
                ALTER TABLE drop_feed
                ADD COLUMN item_image TEXT NOT NULL DEFAULT ''
                '''
            )

        await con.execute('''
            CREATE TABLE IF NOT EXISTS user_inventory (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                item_name TEXT NOT NULL,
                item_image TEXT NOT NULL DEFAULT '',
                value_cents INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL DEFAULT 'available',
                source TEXT NOT NULL DEFAULT 'case',
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        ''')

        await con.execute('''
            CREATE TABLE IF NOT EXISTS user_settings (
                user_id INTEGER PRIMARY KEY,
                steam_trade_url TEXT NOT NULL DEFAULT ''
            )
        ''')
        cur = await con.execute('PRAGMA table_info(user_settings)')
        settings_columns = {row[1] for row in await cur.fetchall()}
        if 'snow_enabled' not in settings_columns:
            await con.execute('ALTER TABLE user_settings ADD COLUMN snow_enabled INTEGER NOT NULL DEFAULT 1')
        if 'telegram_notifications' not in settings_columns:
            await con.execute('ALTER TABLE user_settings ADD COLUMN telegram_notifications INTEGER NOT NULL DEFAULT 0')
        for col, definition in (('reminders_enabled','INTEGER NOT NULL DEFAULT 1'),('light_mode','INTEGER NOT NULL DEFAULT 0'),('sound_enabled','INTEGER NOT NULL DEFAULT 1'),('language','TEXT NOT NULL DEFAULT "ru"'),('upgrade_preferred_chance','INTEGER NOT NULL DEFAULT 25')):
            if col not in settings_columns:
                await con.execute(f'ALTER TABLE user_settings ADD COLUMN {col} {definition}')

        await con.execute('CREATE TABLE IF NOT EXISTS withdraw_limits (user_id INTEGER PRIMARY KEY, last_requested_at REAL NOT NULL)')
        await con.execute("CREATE TABLE IF NOT EXISTS market_withdrawals (id INTEGER PRIMARY KEY AUTOINCREMENT, custom_id TEXT NOT NULL UNIQUE, item_id INTEGER NOT NULL, user_id INTEGER NOT NULL, hash_name TEXT NOT NULL, market_item_id TEXT NOT NULL DEFAULT '', price INTEGER NOT NULL DEFAULT 0, status TEXT NOT NULL DEFAULT 'processing', market_response TEXT NOT NULL DEFAULT '{}', created_at REAL NOT NULL, updated_at REAL NOT NULL)")
        await con.execute("CREATE TABLE IF NOT EXISTS economy_events (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, event_type TEXT NOT NULL, amount_cents INTEGER NOT NULL DEFAULT 0, details_json TEXT NOT NULL DEFAULT '{}', created_at REAL NOT NULL)")

        await con.execute("""
            CREATE TABLE IF NOT EXISTS app_tasks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL,
                description TEXT NOT NULL DEFAULT '',
                reward_cents INTEGER NOT NULL DEFAULT 0,
                active INTEGER NOT NULL DEFAULT 1
            )
        """)
        await con.execute("""
            CREATE TABLE IF NOT EXISTS task_claims (
                user_id INTEGER NOT NULL,
                task_id INTEGER NOT NULL,
                claimed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY(user_id, task_id)
            )
        """)
        await con.execute("""
            CREATE TABLE IF NOT EXISTS race_prizes (
                place INTEGER PRIMARY KEY,
                reward_cents INTEGER NOT NULL DEFAULT 0
            )
        """)

        # Явная регистрация участников реферальной гонки по Telegram user_id.
        await con.execute("""
            CREATE TABLE IF NOT EXISTS race_participants (
                user_id INTEGER PRIMARY KEY,
                joined_at REAL NOT NULL,
                extra_referrals INTEGER NOT NULL DEFAULT 0,
                extra_points INTEGER NOT NULL DEFAULT 0
            )
        """)
        cur = await con.execute('PRAGMA table_info(race_participants)')
        race_participant_columns = {row[1] for row in await cur.fetchall()}
        if 'extra_referrals' not in race_participant_columns:
            await con.execute('ALTER TABLE race_participants ADD COLUMN extra_referrals INTEGER NOT NULL DEFAULT 0')
        if 'extra_points' not in race_participant_columns:
            await con.execute('ALTER TABLE race_participants ADD COLUMN extra_points INTEGER NOT NULL DEFAULT 0')
        await con.execute("""CREATE TABLE IF NOT EXISTS race_settings (
            id INTEGER PRIMARY KEY CHECK(id=1),
            started_at REAL NOT NULL DEFAULT 0,
            ends_at REAL NOT NULL DEFAULT 0,
            active INTEGER NOT NULL DEFAULT 0
        )""")
        await con.execute("INSERT OR IGNORE INTO race_settings(id) VALUES(1)")
        await con.execute("""CREATE TABLE IF NOT EXISTS race_skin_catalog (
            market_hash_name TEXT PRIMARY KEY,
            display_name TEXT NOT NULL,
            image_url TEXT NOT NULL DEFAULT ''
        )""")
        cur = await con.execute('PRAGMA table_info(race_prizes)')
        race_columns = {row[1] for row in await cur.fetchall()}
        if 'skin_image_url' not in race_columns:
            await con.execute("ALTER TABLE race_prizes ADD COLUMN skin_image_url TEXT NOT NULL DEFAULT ''")
        await con.execute("""CREATE TABLE IF NOT EXISTS contract_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            input_value_cents INTEGER NOT NULL,
            output_name TEXT NOT NULL,
            output_image TEXT NOT NULL DEFAULT '',
            output_value_cents INTEGER NOT NULL,
            created_at REAL NOT NULL
        )""")

        cur = await con.execute('PRAGMA table_info(race_prizes)')
        race_columns = {row[1] for row in await cur.fetchall()}
        if 'prize_type' not in race_columns:
            await con.execute("ALTER TABLE race_prizes ADD COLUMN prize_type TEXT NOT NULL DEFAULT 'coins'")
        if 'skin_name' not in race_columns:
            await con.execute("ALTER TABLE race_prizes ADD COLUMN skin_name TEXT NOT NULL DEFAULT ''")

        await con.execute("""
            CREATE TABLE IF NOT EXISTS daily_case_claims (
                user_id INTEGER PRIMARY KEY,
                claimed_at REAL NOT NULL
            )
        """)
        await con.execute("""CREATE TABLE IF NOT EXISTS subscription_cases (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT NOT NULL,
            channel_username TEXT NOT NULL,
            image_path TEXT NOT NULL,
            active INTEGER NOT NULL DEFAULT 1,
            created_at REAL NOT NULL,
            sponsor_url TEXT NOT NULL DEFAULT ''
        )""")
        sub_case_cols = {r[1] for r in await (await con.execute('PRAGMA table_info(subscription_cases)')).fetchall()}
        if 'sponsor_url' not in sub_case_cols:
            await con.execute("ALTER TABLE subscription_cases ADD COLUMN sponsor_url TEXT NOT NULL DEFAULT ''")
        # Claim history is intentionally permanent: subscription cases are only
        # soft-disabled, never hard-deleted, so toggling a campaign cannot reset claims.
        await con.execute("""CREATE TABLE IF NOT EXISTS subscription_case_claims (
            case_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            item_name TEXT NOT NULL,
            value_cents INTEGER NOT NULL,
            claimed_at REAL NOT NULL,
            PRIMARY KEY(case_id,user_id)
        )""")

        await con.execute("""
            CREATE TABLE IF NOT EXISTS app_case_promo_codes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                code TEXT NOT NULL UNIQUE,
                case_id TEXT NOT NULL,
                max_uses INTEGER NOT NULL DEFAULT 1,
                uses INTEGER NOT NULL DEFAULT 0,
                active INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)
        await con.execute("""
            CREATE TABLE IF NOT EXISTS app_case_promo_redemptions (
                promo_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                redeemed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY(promo_id, user_id)
            )
        """)

        await con.execute("""
            CREATE TABLE IF NOT EXISTS upgrade_catalog (
                market_hash_name TEXT PRIMARY KEY,
                display_name TEXT NOT NULL,
                image_url TEXT NOT NULL DEFAULT '',
                price_cents INTEGER NOT NULL,
                price_text TEXT NOT NULL DEFAULT 'Steam Market snapshot',
                fetched_at REAL NOT NULL
            )
        """)

        # Миграция старых заданий без потери данных.
        cur = await con.execute('PRAGMA table_info(app_tasks)')
        task_columns = {row[1] for row in await cur.fetchall()}
        if 'task_type' not in task_columns:
            await con.execute("ALTER TABLE app_tasks ADD COLUMN task_type TEXT NOT NULL DEFAULT 'manual'")
        if 'channel_username' not in task_columns:
            await con.execute("ALTER TABLE app_tasks ADD COLUMN channel_username TEXT NOT NULL DEFAULT ''")
        if 'task_link' not in task_columns:
            await con.execute("ALTER TABLE app_tasks ADD COLUMN task_link TEXT NOT NULL DEFAULT ''")
        if 'channel_photo_url' not in task_columns:
            await con.execute("ALTER TABLE app_tasks ADD COLUMN channel_photo_url TEXT NOT NULL DEFAULT ''")
        await con.execute("CREATE TABLE IF NOT EXISTS daily_username_claims (user_id INTEGER NOT NULL, claim_date TEXT NOT NULL, claimed_at REAL NOT NULL, PRIMARY KEY(user_id,claim_date))")
        await con.execute("CREATE TABLE IF NOT EXISTS task_submissions (id INTEGER PRIMARY KEY AUTOINCREMENT,user_id INTEGER NOT NULL,task_id INTEGER NOT NULL,status TEXT NOT NULL DEFAULT 'pending',submitted_at REAL NOT NULL,reviewed_at REAL NOT NULL DEFAULT 0,UNIQUE(user_id,task_id))")

        # Создаём строки призов, чтобы админ всегда видел все 10 мест.
        for place in range(1, 11):
            await con.execute(
                'INSERT OR IGNORE INTO race_prizes(place,reward_cents) VALUES(?,?)',
                (place, 0)
            )

        await con.execute('''
            CREATE TABLE IF NOT EXISTS game_actions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                game TEXT NOT NULL,
                amount INTEGER NOT NULL,
                detail TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        ''')
        # Telegram Stars top-ups: pending invoices and immutable payment ids.
        await con.execute('''CREATE TABLE IF NOT EXISTS star_payments (
            id INTEGER PRIMARY KEY AUTOINCREMENT, payload TEXT NOT NULL UNIQUE, user_id INTEGER NOT NULL,
            stars INTEGER NOT NULL, credit_cents INTEGER NOT NULL, status TEXT NOT NULL DEFAULT 'pending',
            telegram_charge_id TEXT NOT NULL DEFAULT '', provider_charge_id TEXT NOT NULL DEFAULT '',
            created_at REAL NOT NULL, paid_at REAL NOT NULL DEFAULT 0, refunded_at REAL NOT NULL DEFAULT 0
        )''')
        await con.execute('''CREATE UNIQUE INDEX IF NOT EXISTS idx_star_payments_charge ON star_payments(telegram_charge_id) WHERE telegram_charge_id<>'' ''')
        await con.execute('''CREATE TABLE IF NOT EXISTS star_payment_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, event_type TEXT NOT NULL,
            stars INTEGER NOT NULL DEFAULT 0, amount_cents INTEGER NOT NULL DEFAULT 0,
            telegram_charge_id TEXT NOT NULL DEFAULT '', details_json TEXT NOT NULL DEFAULT '{}', created_at REAL NOT NULL
        )''')

        # JAKONI ARENA: rooms, safe attempts and timed events. Additive migrations only.
        await con.execute('''CREATE TABLE IF NOT EXISTS battles (
            id INTEGER PRIMARY KEY AUTOINCREMENT, creator_id INTEGER NOT NULL,
            case_id TEXT NOT NULL, case_price_cents INTEGER NOT NULL,
            max_players INTEGER NOT NULL, rounds INTEGER NOT NULL,
            status TEXT NOT NULL DEFAULT 'waiting', created_at REAL NOT NULL,
            expires_at REAL NOT NULL, finished_at REAL NOT NULL DEFAULT 0,
            winner_ids_json TEXT NOT NULL DEFAULT '[]', pot_cents INTEGER NOT NULL DEFAULT 0,
            fee_cents INTEGER NOT NULL DEFAULT 0, payout_cents INTEGER NOT NULL DEFAULT 0,
            result_json TEXT NOT NULL DEFAULT '{}'
        )''')
        await con.execute('''CREATE TABLE IF NOT EXISTS battle_players (
            id INTEGER PRIMARY KEY AUTOINCREMENT, battle_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL, display_name TEXT NOT NULL DEFAULT '',
            stake_cents INTEGER NOT NULL, score_cents INTEGER NOT NULL DEFAULT 0,
            items_json TEXT NOT NULL DEFAULT '[]', joined_at REAL NOT NULL,
            is_bot INTEGER NOT NULL DEFAULT 0, UNIQUE(battle_id,user_id)
        )''')
        # Additive migrations for existing battle tables.
        player_columns = await (await con.execute('PRAGMA table_info(battle_players)')).fetchall()
        if 'is_bot' not in {row[1] for row in player_columns}:
            await con.execute('ALTER TABLE battle_players ADD COLUMN is_bot INTEGER NOT NULL DEFAULT 0')
        # Additive migration: synchronized battle reveal start time.
        battle_columns = await (await con.execute('PRAGMA table_info(battles)')).fetchall()
        if 'reveal_started_at' not in {row[1] for row in battle_columns}:
            await con.execute('ALTER TABLE battles ADD COLUMN reveal_started_at REAL NOT NULL DEFAULT 0')
        await con.execute('CREATE INDEX IF NOT EXISTS idx_battles_status ON battles(status,created_at)')
        await con.execute('''CREATE TABLE IF NOT EXISTS safe_attempts (
            user_id INTEGER PRIMARY KEY, last_attempt_at REAL NOT NULL,
            attempts INTEGER NOT NULL DEFAULT 0, wins INTEGER NOT NULL DEFAULT 0
        )''')
        await con.execute('''CREATE TABLE IF NOT EXISTS app_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT NOT NULL,
            description TEXT NOT NULL DEFAULT '', starts_at REAL NOT NULL,
            ends_at REAL NOT NULL, reward_cents INTEGER NOT NULL DEFAULT 0,
            max_winners INTEGER NOT NULL DEFAULT 3, active INTEGER NOT NULL DEFAULT 1,
            created_at REAL NOT NULL
        )''')
        await con.execute('''CREATE TABLE IF NOT EXISTS app_event_participants (
            event_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
            joined_at REAL NOT NULL, PRIMARY KEY(event_id,user_id)
        )''')
        await con.execute('''CREATE TABLE IF NOT EXISTS inventory_gifts (
            id INTEGER PRIMARY KEY AUTOINCREMENT, item_id INTEGER NOT NULL,
            sender_id INTEGER NOT NULL, recipient_id INTEGER NOT NULL,
            item_name TEXT NOT NULL, value_cents INTEGER NOT NULL DEFAULT 0,
            created_at REAL NOT NULL
        )''')
        await con.execute('''CREATE TABLE IF NOT EXISTS skin_market_listings (
            id INTEGER PRIMARY KEY AUTOINCREMENT, item_id INTEGER NOT NULL UNIQUE,
            seller_id INTEGER NOT NULL, price_cents INTEGER NOT NULL,
            status TEXT NOT NULL DEFAULT 'active', buyer_id INTEGER NOT NULL DEFAULT 0,
            created_at REAL NOT NULL, bought_at REAL NOT NULL DEFAULT 0
        )''')
        await con.commit()

    # Первичное заполнение фиксированного каталога LIS-SKINS; цены сохраняются в SQLite.
    global _upgrade_population_task
    if _upgrade_population_task is None or _upgrade_population_task.done():
        _upgrade_population_task = asyncio.create_task(populate_upgrade_catalog())


async def touch_app_user_profile(con, user):
    """Store the Telegram profile supplied in the signed Mini App initData."""
    uid = int(user['id'])
    now = time.time()
    display_name = ' '.join(x for x in (str(user.get('first_name') or '').strip(), str(user.get('last_name') or '').strip()) if x)
    username = str(user.get('username') or '').strip()
    photo_url = str(user.get('photo_url') or '').strip()
    await con.execute('''
        INSERT INTO app_user_profiles(user_id,display_name,username,photo_url,first_seen_at,last_seen_at)
        VALUES(?,?,?,?,?,?)
        ON CONFLICT(user_id) DO UPDATE SET
            display_name=CASE WHEN excluded.display_name<>'' THEN excluded.display_name ELSE app_user_profiles.display_name END,
            username=CASE WHEN excluded.username<>'' THEN excluded.username ELSE app_user_profiles.username END,
            photo_url=CASE WHEN excluded.photo_url<>'' THEN excluded.photo_url ELSE app_user_profiles.photo_url END,
            last_seen_at=excluded.last_seen_at
    ''', (uid, display_name, username, photo_url, now, now))


# =========================================================
# MAIN
# =========================================================

@app.get('/')
async def index():
    return FileResponse(
        WEB_DIR / 'index.html',
        headers={
            'Cache-Control': 'no-store, no-cache, must-revalidate, max-age=0',
            'Pragma': 'no-cache',
            'Expires': '0'
        }
    )


# =========================================================
# USER PROFILE
# =========================================================


async def ensure_profile_progress_schema(con):
    await con.execute("""CREATE TABLE IF NOT EXISTS app_profile_daily_visits (
        user_id INTEGER NOT NULL, visit_date TEXT NOT NULL,
        PRIMARY KEY(user_id, visit_date))""")
    await con.execute('''CREATE TABLE IF NOT EXISTS app_profile_medal_rewards (
        user_id INTEGER NOT NULL, group_key TEXT NOT NULL, threshold INTEGER NOT NULL,
        reward_cents INTEGER NOT NULL, granted_at REAL NOT NULL,
        PRIMARY KEY(user_id,group_key,threshold))''')
    await con.execute("""CREATE TABLE IF NOT EXISTS app_topup_promos (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        code TEXT NOT NULL UNIQUE,
        percent INTEGER NOT NULL,
        max_uses INTEGER NOT NULL,
        uses INTEGER NOT NULL DEFAULT 0,
        active INTEGER NOT NULL DEFAULT 1,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
    await con.execute("""CREATE TABLE IF NOT EXISTS app_topup_promo_redemptions (
        promo_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
        payment_payload TEXT NOT NULL UNIQUE,
        bonus_cents INTEGER NOT NULL DEFAULT 0,
        redeemed_at REAL NOT NULL,
        PRIMARY KEY(promo_id,user_id))""")
    cur = await con.execute('PRAGMA table_info(app_topup_promos)')
    promo_cols = {r[1] for r in await cur.fetchall()}
    if 'expires_at' not in promo_cols:
        await con.execute('ALTER TABLE app_topup_promos ADD COLUMN expires_at REAL NOT NULL DEFAULT 0')
    if 'auto_generated' not in promo_cols:
        await con.execute('ALTER TABLE app_topup_promos ADD COLUMN auto_generated INTEGER NOT NULL DEFAULT 0')
    cur = await con.execute("PRAGMA table_info(star_payments)")
    cols = {r[1] for r in await cur.fetchall()}
    for col, definition in (
        ('base_credit_cents', "INTEGER NOT NULL DEFAULT 0"),
        ('promo_id', "INTEGER NOT NULL DEFAULT 0"),
        ('promo_code', "TEXT NOT NULL DEFAULT ''"),
        ('promo_bonus_cents', "INTEGER NOT NULL DEFAULT 0"),
    ):
        if col not in cols:
            await con.execute(f"ALTER TABLE star_payments ADD COLUMN {col} {definition}")


async def get_profile_medals(con, uid):
    await ensure_task_schema(con)
    # Counters are based on actual persisted activity, not client-side clicks.
    async def count(sql, args=(uid,)):
        cur = await con.execute(sql, args)
        row = await cur.fetchone()
        return int(row[0] or 0)

    cases = await count("SELECT COUNT(*) FROM game_actions WHERE user_id=? AND game IN ('case','promo_case')")
    upgrades = await count("SELECT COUNT(*) FROM game_actions WHERE user_id=? AND game='upgrade'")
    contracts = await count("SELECT COUNT(*) FROM game_actions WHERE user_id=? AND game='contract'")
    tasks = await count("SELECT COUNT(*) FROM task_claims WHERE user_id=?")
    referrals = await count("SELECT COUNT(*) FROM users WHERE referrer_id=?", (uid,))
    today = time.strftime('%Y-%m-%d', time.gmtime())
    await con.execute("INSERT OR IGNORE INTO app_profile_daily_visits(user_id,visit_date) VALUES(?,?)", (uid,today))
    visits = await count("SELECT COUNT(*) FROM app_profile_daily_visits WHERE user_id=?")
    groups = [
        ('Кейсы', '🎁', cases, [(1,'Первый дроп'),(25,'Ловец дропа'),(100,'Мастер кейсов')]),
        ('Апгрейды', '⚡', upgrades, [(1,'Первый апгрейд'),(25,'На подъёме'),(100,'На высоте')]),
        ('Контракты', '📜', contracts, [(1,'Первый контракт'),(25,'Мастер сборки'),(100,'Мастер цеха')]),
        ('Календарь', '📅', visits, [(1,'Первый визит'),(7,'Частый гость'),(30,'Свой игрок')]),
        ('Задания', '☑️', tasks, [(1,'Отличник'),(25,'Успешный старт'),(100,'Мастер заданий')]),
        ('Друзья', '👥', referrals, [(1,'Первый друг'),(5,'Своя команда'),(20,'Круг друзей')]),
    ]
    # One-time automatic rewards for each earned medal. Amounts are deliberately
    # not returned to the client or displayed inside the medal/rank cards.
    medal_rewards={1:500,25:1000,100:2000}
    result=[]
    unlocked=0
    for title, icon, value, levels in groups:
        items=[]
        for threshold,label in levels:
            done=value>=threshold
            unlocked += int(done)
            if done:
                cur=await con.execute('INSERT OR IGNORE INTO app_profile_medal_rewards(user_id,group_key,threshold,reward_cents,granted_at) VALUES(?,?,?,?,?)',
                    (uid,title,threshold,medal_rewards.get(threshold,500),time.time()))
                if cur.rowcount:
                    reward=medal_rewards.get(threshold,500)
                    await con.execute('UPDATE users SET balance_cents=balance_cents+?,total_earned_cents=total_earned_cents+? WHERE user_id=?',(reward,reward,uid))
                    await con.execute('INSERT INTO ledger(user_id,amount_cents,reason) VALUES(?,?,?)',(uid,reward,f'Награда за достижение: {label}'))
                    await con.execute('INSERT INTO economy_events(user_id,event_type,amount_cents,details_json,created_at) VALUES(?,?,?,?,?)',(uid,'profile_medal_reward',reward,json.dumps({'group':title,'medal':label,'threshold':threshold},ensure_ascii=False),time.time()))
            items.append({'title':label,'threshold':threshold,'unlocked':done})
        result.append({'title':title,'icon':icon,'count':value,'items':items})
    rank = ('Новичок' if unlocked < 3 else 'Боец' if unlocked < 7 else 'Ветеран' if unlocked < 12 else 'Элита' if unlocked < 16 else 'Легенда')
    return {'groups':result,'unlocked':unlocked,'total':18,'rank':rank}


# =========================================================
# WEEKLY CASHBACK — settled in Moscow time, idempotent per user/week
# =========================================================
CASHBACK_TZ = ZoneInfo('Europe/Moscow')
CASHBACK_MIN_CENTS = 5000  # 50 crystals

async def ensure_cashback_schema(con):
    await con.execute("""CREATE TABLE IF NOT EXISTS app_cashback_weeks (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL,
        week_start REAL NOT NULL,
        week_end REAL NOT NULL,
        net_cents INTEGER NOT NULL DEFAULT 0,
        rate_percent INTEGER NOT NULL DEFAULT 0,
        cashback_cents INTEGER NOT NULL DEFAULT 0,
        status TEXT NOT NULL DEFAULT 'none',
        expires_at REAL NOT NULL,
        created_at REAL NOT NULL,
        claimed_at REAL,
        UNIQUE(user_id, week_start)
    )""")
    await con.execute('CREATE INDEX IF NOT EXISTS idx_app_cashback_user_status ON app_cashback_weeks(user_id,status,expires_at)')


def _cashback_week_start(value):
    local = value.astimezone(CASHBACK_TZ)
    # Python Monday=0; Sunday is 6.
    days_since_sunday = (local.weekday() + 1) % 7
    return (local.replace(hour=0, minute=0, second=0, microsecond=0) - dt.timedelta(days=days_since_sunday))


def _cashback_epoch(value):
    return value.astimezone(CASHBACK_TZ).timestamp()

async def _cashback_lifetime_deposits(con, uid):
    # Confirmed Stars deposits and their refunds only; promo/referral bonuses do not raise the tier.
    cur = await con.execute("SELECT COALESCE(SUM(amount_cents),0) FROM ledger WHERE user_id=? AND UPPER(reason) LIKE '%TELEGRAM STARS%'", (uid,))
    return max(0, int((await cur.fetchone())[0] or 0))

async def _cashback_tier(con, uid):
    deposits = await _cashback_lifetime_deposits(con, uid)
    if deposits >= 3_000_000:
        return 10, deposits, '10%'
    if deposits >= 1_000_000:
        return 7, deposits, '7%'
    return 5, deposits, '5%'

async def _settle_cashback_weeks(con, uid, now_epoch=None):
    await ensure_cashback_schema(con)
    now = dt.datetime.fromtimestamp(now_epoch or time.time(), CASHBACK_TZ)
    current_week = _cashback_week_start(now)
    if current_week.timestamp() <= 0:
        return
    # Find the first week with financial activity, then settle every completed week once.
    cur = await con.execute('SELECT MIN(created_at) FROM ledger WHERE user_id=?', (uid,))
    first = (await cur.fetchone())[0]
    if not first:
        return
    try:
        first_dt = dt.datetime.fromisoformat(str(first).replace('Z','+00:00'))
        if first_dt.tzinfo is None:
            first_dt = first_dt.replace(tzinfo=dt.timezone.utc)
        week = _cashback_week_start(first_dt.astimezone(CASHBACK_TZ))
    except Exception:
        week = current_week - dt.timedelta(days=7)
    # Keep a rolling 12-week history; older claim windows have already expired.
    cutoff_week = current_week - dt.timedelta(days=84)
    if week < cutoff_week:
        week = cutoff_week
    if week >= current_week:
        week = current_week - dt.timedelta(days=7)
    while week < current_week:
        week_end = week + dt.timedelta(days=7)
        start_utc = week.astimezone(dt.timezone.utc).replace(tzinfo=None).strftime('%Y-%m-%d %H:%M:%S')
        end_utc = week_end.astimezone(dt.timezone.utc).replace(tzinfo=None).strftime('%Y-%m-%d %H:%M:%S')
        start_epoch = week.timestamp()
        end_epoch = week_end.timestamp()
        expires = (week_end + dt.timedelta(days=2)).timestamp()  # Tuesday 00:00 Moscow
        cur = await con.execute('SELECT 1 FROM app_cashback_weeks WHERE user_id=? AND week_start=?', (uid, start_epoch))
        exists = await cur.fetchone()
        if not exists:
            # Do not let a previously claimed cashback become a new cashback-eligible bonus.
            cur = await con.execute("SELECT COALESCE(SUM(amount_cents),0) FROM ledger WHERE user_id=? AND datetime(created_at)>=datetime(?) AND datetime(created_at)<datetime(?) AND reason<>'Еженедельный кешбэк'", (uid, start_utc, end_utc))
            net = int((await cur.fetchone())[0] or 0)
            # Consuming an inventory item in an upgrade is a game expense. A drop is NOT
            # a return until the item is sold and its crystals are actually credited.
            cur = await con.execute("SELECT COALESCE(SUM(amount_cents),0) FROM economy_events WHERE user_id=? AND event_type IN ('upgrade_attempt','mystery_upgrade') AND created_at>=? AND created_at<?", (uid, start_epoch, end_epoch))
            upgrade_stakes = int((await cur.fetchone())[0] or 0)
            net -= upgrade_stakes
            # Some game modes do not write to the wallet ledger. Include their actual
            # wallet-equivalent result exactly once; case/sell actions are already in ledger.
            cur = await con.execute("""SELECT COALESCE(SUM(amount),0) FROM game_actions
                WHERE user_id=? AND game IN ('battle_entry','battle_refund','safe','contract','market_buy','market_sale')
                AND datetime(created_at)>=datetime(?) AND datetime(created_at)<datetime(?)""", (uid,start_utc,end_utc))
            net += int((await cur.fetchone())[0] or 0)
            # A successfully accepted Steam withdrawal is a value leaving the user's account.
            try:
                cur = await con.execute("""SELECT COALESCE(SUM(i.value_cents),0)
                    FROM market_withdrawals w JOIN user_inventory i ON i.id=w.item_id
                    WHERE w.user_id=? AND w.status='accepted' AND w.updated_at>=? AND w.updated_at<?""", (uid, start_epoch, end_epoch))
                net -= int((await cur.fetchone())[0] or 0)
            except Exception:
                # Older databases may not yet have the optional withdrawal metadata.
                pass
            # Tier is determined by confirmed deposits accumulated by the end of THIS week.
            cur = await con.execute("SELECT COALESCE(SUM(amount_cents),0) FROM ledger WHERE user_id=? AND UPPER(reason) LIKE '%TELEGRAM STARS%' AND datetime(created_at)<datetime(?)", (uid, end_utc))
            deposits_asof = max(0, int((await cur.fetchone())[0] or 0))
            rate = 10 if deposits_asof >= 3_000_000 else 7 if deposits_asof >= 1_000_000 else 5
            cashback = (abs(net) * rate) // 100 if net < 0 else 0
            status = 'available' if cashback >= CASHBACK_MIN_CENTS else ('below_min' if cashback > 0 else 'none')
            await con.execute("""INSERT OR IGNORE INTO app_cashback_weeks
                (user_id,week_start,week_end,net_cents,rate_percent,cashback_cents,status,expires_at,created_at)
                VALUES(?,?,?,?,?,?,?,?,?)""",
                (uid,start_epoch,end_epoch,net,rate,cashback,status,expires,time.time()))
        week = week_end
    # Expiration is strict: Tuesday 00:00 Moscow and later is too late to claim.
    await con.execute("UPDATE app_cashback_weeks SET status='expired' WHERE user_id=? AND status='available' AND expires_at<=?", (uid, now.timestamp()))

@app.get('/api/cashback')
async def get_weekly_cashback(user=Depends(authorized_user)):
    uid=int(user['id']); now=time.time()
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        await con.execute('BEGIN IMMEDIATE')
        await _settle_cashback_weeks(con,uid,now)
        rate,deposits,label=await _cashback_tier(con,uid)
        cur=await con.execute("SELECT COALESCE(SUM(cashback_cents),0),MIN(expires_at) FROM app_cashback_weeks WHERE user_id=? AND status='available'",(uid,))
        available,expires=await cur.fetchone()
        cur=await con.execute("""SELECT week_start,week_end,net_cents,rate_percent,cashback_cents,status,expires_at,claimed_at
            FROM app_cashback_weeks WHERE user_id=? ORDER BY week_start DESC LIMIT 12""",(uid,))
        rows=await cur.fetchall()
        await con.commit()
    history=[]
    for a,b,net,r,c,status,exp,claimed in rows:
        history.append({'week_start':a,'week_end':b,'net_cents':int(net or 0),'rate_percent':int(r or 0),'cashback_cents':int(c or 0),'status':status,'expires_at':exp,'claimed_at':claimed})
    return {'ok':True,'rate_percent':rate,'tier_label':label,'lifetime_deposits_cents':deposits,
            'available_cents':int(available or 0),'expires_at':expires,'minimum_cents':CASHBACK_MIN_CENTS,
            'history':history,'timezone':'Europe/Moscow'}

@app.post('/api/cashback/claim')
async def claim_weekly_cashback(user=Depends(authorized_user)):
    uid=int(user['id']); now=time.time()
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        await con.execute('BEGIN IMMEDIATE')
        await _settle_cashback_weeks(con,uid,now)
        cur=await con.execute("SELECT COALESCE(SUM(cashback_cents),0) FROM app_cashback_weeks WHERE user_id=? AND status='available' AND expires_at>?",(uid,now))
        amount=int((await cur.fetchone())[0] or 0)
        if amount < CASHBACK_MIN_CENTS:
            await con.rollback()
            raise HTTPException(400,'Сейчас нет доступного кешбэка для получения')
        cur=await con.execute("UPDATE app_cashback_weeks SET status='claimed',claimed_at=? WHERE user_id=? AND status='available' AND expires_at>?",(now,uid,now))
        if cur.rowcount<=0:
            await con.rollback()
            raise HTTPException(409,'Кешбэк уже получен или срок его действия истёк')
        await con.execute('UPDATE users SET balance_cents=balance_cents+?,total_earned_cents=total_earned_cents+? WHERE user_id=?',(amount,amount,uid))
        await con.execute('INSERT INTO ledger(user_id,amount_cents,reason) VALUES(?,?,?)',(uid,amount,'Еженедельный кешбэк'))
        await con.execute("INSERT INTO economy_events(user_id,event_type,amount_cents,details_json,created_at) VALUES(?,?,?,?,?)",(uid,'weekly_cashback_claim',amount,json.dumps({'weeks_claimed':cur.rowcount},ensure_ascii=False),now))
        await con.commit()
    return {'ok':True,'claimed_cents':amount,'message':f'Начислено {amount/100:.2f} 🌑'}


async def cashback_settlement_worker():
    first_run = True
    while True:
        try:
            local_now = dt.datetime.now(CASHBACK_TZ)
            # Catch up on startup/restarts, then run the global settlement at Sunday 00:00
            # and expiry sweep at Tuesday 00:00 (Moscow time).
            due = first_run or (local_now.weekday() == 6 and local_now.hour == 0 and local_now.minute < 2) or (local_now.weekday() == 1 and local_now.hour == 0 and local_now.minute < 2)
            if due:
                async with aiosqlite.connect(DB_PATH, timeout=30) as con:
                    await ensure_cashback_schema(con)
                    cutoff_utc = (local_now - dt.timedelta(days=84)).astimezone(dt.timezone.utc).replace(tzinfo=None).strftime('%Y-%m-%d %H:%M:%S')
                    cur = await con.execute('SELECT DISTINCT user_id FROM ledger WHERE datetime(created_at)>=datetime(?)', (cutoff_utc,))
                    user_ids = [int(r[0]) for r in await cur.fetchall()]
                    now_epoch = time.time()
                    for target_uid in user_ids:
                        await _settle_cashback_weeks(con, target_uid, now_epoch)
                    await con.execute("UPDATE app_cashback_weeks SET status='expired' WHERE status='available' AND expires_at<=?", (now_epoch,))
                    await con.commit()
            first_run = False
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            print('[JAKONI cashback] settlement worker:', type(exc).__name__, str(exc)[:240])
        await asyncio.sleep(60)


_cashback_settlement_task = None


# =========================================================
# CASE BUILDER — persistent custom cases and complete CS2 item catalogue
# =========================================================
_CASE_BUILDER_CATALOG_CACHE = {}
_CASE_BUILDER_CATALOG_AT = 0.0
_CASE_BUILDER_CATALOG_LOCK = asyncio.Lock()

async def ensure_case_builder_schema():
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        await con.execute("""CREATE TABLE IF NOT EXISTS custom_cases (
            id TEXT PRIMARY KEY, payload TEXT NOT NULL, created_at REAL NOT NULL,
            updated_at REAL NOT NULL)""")
        await con.commit()

async def load_custom_cases():
    """Merge persistent admin-created cases into the existing live case list."""
    await ensure_case_builder_schema()
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        cur = await con.execute("SELECT payload FROM custom_cases ORDER BY created_at ASC")
        rows = await cur.fetchall()
    custom = []
    for (raw,) in rows:
        try:
            item = json.loads(raw)
            if isinstance(item, dict) and item.get('id','').startswith('custom_'):
                custom.append(item)
        except Exception:
            continue
    global CASES
    CASES[:] = [c for c in CASES if not str(c.get('id','')).startswith('custom_')]
    CASES.extend(custom)
    return custom

@app.get('/api/admin/case-builder/catalog')
async def admin_case_builder_catalog(category: str = 'all', q: str = '', limit: int = 250, user=Depends(authorized_user)):
    require_admin(user)
    global _CASE_BUILDER_CATALOG_CACHE, _CASE_BUILDER_CATALOG_AT
    now = time.time()
    if not _CASE_BUILDER_CATALOG_CACHE or now - _CASE_BUILDER_CATALOG_AT > IMAGE_CACHE_TTL:
        async with _CASE_BUILDER_CATALOG_LOCK:
            if not _CASE_BUILDER_CATALOG_CACHE or time.time() - _CASE_BUILDER_CATALOG_AT > IMAGE_CACHE_TTL:
                feeds = {
                    'skins': 'skins.json', 'stickers': 'stickers.json', 'agents': 'agents.json',
                    'knives_gloves': 'skins.json', 'patches': 'patches.json',
                    'collectibles': 'collectibles.json'
                }
                merged = {}
                timeout = aiohttp.ClientTimeout(total=90, connect=12, sock_read=30)
                async with aiohttp.ClientSession(timeout=timeout, headers={'User-Agent':'JAKONI-UP/CaseBuilder'}) as session:
                    for cat, filename in feeds.items():
                        if cat in ('skins','knives_gloves') and filename == 'skins.json' and 'skins' in merged:
                            continue
                        url = f'https://raw.githubusercontent.com/ByMykel/CSGO-API/main/public/api/en/{filename}'
                        try:
                            async with session.get(url) as resp:
                                if resp.status != 200: continue
                                payload = await resp.json(content_type=None)
                            if not isinstance(payload, list): continue
                            for row in payload:
                                if not isinstance(row, dict): continue
                                name = str(row.get('market_hash_name') or row.get('name') or '').strip()
                                image = str(row.get('image') or '').strip()
                                if not name or not image.startswith('https://'): continue
                                rarity = row.get('rarity') or {}
                                if isinstance(rarity, dict): rarity = rarity.get('name','')
                                kind = cat
                                if cat == 'skins':
                                    weapon = row.get('weapon') or {}
                                    wname = str(weapon.get('name') if isinstance(weapon,dict) else weapon)
                                    if 'knife' in wname.lower() or 'glove' in wname.lower(): kind='knives_gloves'
                                    else: kind='skins'
                                merged.setdefault(kind, []).append({
                                    'id':str(row.get('id') or normalize_skin_image_name(name)),
                                    'name':name, 'image':image, 'rarity':str(rarity or ''),
                                    'kind':kind
                                })
                        except Exception as exc:
                            print(f'[CASE_BUILDER_CATALOG] {filename}: {type(exc).__name__}: {exc}')
                for key in ('skins','knives_gloves','stickers','agents','patches','collectibles'):
                    merged.setdefault(key, [])
                _CASE_BUILDER_CATALOG_CACHE = merged
                _CASE_BUILDER_CATALOG_AT = time.time()
                # Populate shared image map so selected agents/stickers resolve
                # identically in case detail, roulette and drop feed.
                for records in merged.values():
                    for row in records:
                        k = normalize_skin_image_name(row['name'])
                        if k: _catalog_images[k] = row['image']
    allowed = {'all':None,'skins':'skins','knives_gloves':'knives_gloves','stickers':'stickers','agents':'agents','patches':'patches','collectibles':'collectibles'}
    selected = allowed.get(category, None)
    records = []
    for key, items in _CASE_BUILDER_CATALOG_CACHE.items():
        if selected and key != selected: continue
        records.extend(items)
    query = normalize_skin_image_name(q)
    if query:
        records = [x for x in records if query in normalize_skin_image_name(x['name'])]
    records.sort(key=lambda x:x['name'].casefold())
    limit = max(1,min(500,int(limit or 250)))
    return {'items':records[:limit], 'total':len(records), 'categories':{k:len(v) for k,v in _CASE_BUILDER_CATALOG_CACHE.items()}}

@app.get('/api/admin/case-builder/cases')
async def admin_case_builder_cases(user=Depends(authorized_user)):
    require_admin(user)
    custom = await load_custom_cases()
    builtins = [dict(c, builtin=True) for c in CASES if not str(c.get('id','')).startswith('custom_')]
    return {'cases':builtins + [dict(c, builtin=False) for c in custom]}

@app.post('/api/admin/case-builder/cases')
async def admin_case_builder_save(payload: dict, user=Depends(authorized_user)):
    require_admin(user)
    await ensure_case_builder_schema()
    case_id = str(payload.get('id') or '').strip()
    if not case_id:
        case_id = 'custom_' + secrets.token_hex(6)
    builtin_ids = {str(c.get('id')) for c in _CASES_BASELINE}
    if case_id not in builtin_ids and not re.fullmatch(r'custom_[a-f0-9]{6,24}',case_id):
        raise HTTPException(400,'Некорректный ID кейса')
    name = re.sub(r'\s+',' ',str(payload.get('name') or '').strip())[:64]
    if not name: raise HTTPException(400,'Укажи название кейса')
    try:
        price = int(payload.get('price_cents',0))
    except Exception: raise HTTPException(400,'Некорректная цена')
    if not 0 <= price <= 100000000: raise HTTPException(400,'Цена вне допустимого диапазона')
    incoming = payload.get('items')
    if not isinstance(incoming,list) or not incoming: raise HTTPException(400,'Добавь хотя бы один предмет')
    items=[]
    for row in incoming[:300]:
        if not isinstance(row,dict): continue
        item_name=str(row.get('name') or '').strip()[:180]
        kind=str(row.get('kind') or 'Other')[:32]
        value=int(row.get('value_cents') or 0)
        if not item_name or value < 0: continue
        # The catalog item ID/name is retained exactly; this is also the resolver key.
        items.append((item_name,kind,value,value))
    if not items: raise HTTPException(400,'Нет корректных предметов')
    cover = str(payload.get('case_image_url') or '').strip()[:1000]
    if cover and not (cover.startswith('https://') or cover.startswith('/static/')):
        raise HTTPException(400,'Обложка должна быть HTTPS-ссылкой или локальным файлом')
    previous = next((c for c in _CASES_BASELINE if c['id']==case_id), {})
    try: display_order = max(1, min(999, int(payload.get('display_order', previous.get('display_order', 999)))))
    except Exception: display_order = int(previous.get('display_order', 999) or 999)
    border_style = str(payload.get('border_style', previous.get('border_style', 'purple')))
    if border_style not in ('none','purple','red','green','orange','blue'): border_style = 'purple'
    case = {'id':case_id,'name':name.upper(),'emoji':str(payload.get('emoji') or previous.get('emoji') or '🎁'),
            'case_market_name':str(previous.get('case_market_name') or ''),
            'case_image_url':cover or previous.get('case_image_url',''),
            'price':price,'lo':min(x[2] for x in items),
            'hi':max(x[3] for x in items),'color':str(payload.get('color') or previous.get('color') or '#8065ff')[:16],
            'display_order':display_order, 'is_hit':bool(payload.get('is_hit', previous.get('is_hit', False))),
            'border_style':border_style,
            'items':items,'is_custom':case_id.startswith('custom_')}
    now=time.time()
    async with aiosqlite.connect(DB_PATH,timeout=30) as con:
        await con.execute('INSERT INTO custom_cases(id,payload,created_at,updated_at) VALUES(?,?,?,?) ON CONFLICT(id) DO UPDATE SET payload=excluded.payload,updated_at=excluded.updated_at',
                          (case_id,json.dumps(case,ensure_ascii=False),now,now))
        await con.commit()
    await load_custom_cases()
    return {'ok':True,'case':case}

@app.delete('/api/admin/case-builder/cases/{case_id}')
async def admin_case_builder_delete(case_id: str, user=Depends(authorized_user)):
    require_admin(user)
    if not case_id.startswith('custom_'): raise HTTPException(400,'Стандартные кейсы нельзя удалить')
    async with aiosqlite.connect(DB_PATH,timeout=30) as con:
        await con.execute('DELETE FROM custom_cases WHERE id=?',(case_id,))
        await con.commit()
    await load_custom_cases()
    return {'ok':True}

@app.post('/api/admin/case-builder/upload-cover')
async def admin_case_builder_upload_cover(payload: dict, user=Depends(authorized_user)):
    require_admin(user)
    data=str(payload.get('data') or '')
    if ',' in data: data=data.split(',',1)[1]
    try: raw=base64.b64decode(data,validate=True)
    except Exception: raise HTTPException(400,'Некорректное изображение')
    if len(raw)>5*1024*1024: raise HTTPException(413,'Максимальный размер обложки — 5 МБ')
    ext=str(payload.get('ext') or 'png').lower()
    if ext not in ('png','jpg','jpeg','webp'): raise HTTPException(400,'Формат: PNG, JPG или WEBP')
    folder=WEB_DIR/'assets'/'cases'/'custom'
    folder.mkdir(parents=True,exist_ok=True)
    filename='case-'+secrets.token_hex(8)+'.'+('jpg' if ext=='jpeg' else ext)
    (folder/filename).write_bytes(raw)
    return {'ok':True,'url':'/static/assets/cases/custom/'+filename}

@app.get('/api/admin/case-builder/image-check')
async def admin_case_builder_image_check(name: str, user=Depends(authorized_user)):
    require_admin(user)
    url=await get_catalog_image(name)
    return {'name':name,'image_url':url,'found':bool(url)}


@app.on_event('startup')
async def start_cashback_settlement_worker():
    global _cashback_settlement_task
    if _cashback_settlement_task is None or _cashback_settlement_task.done():
        _cashback_settlement_task = asyncio.create_task(cashback_settlement_worker())


@app.get('/api/balance')
async def fast_user_balance(user=Depends(authorized_user)):
    """Small read-only balance endpoint for instant header rendering."""
    uid = int(user['id'])
    try:
        async with aiosqlite.connect(DB_PATH, timeout=5) as con:
            cur = await con.execute('SELECT balance_cents FROM users WHERE user_id=?', (uid,))
            row = await cur.fetchone()
    except Exception as exc:
        print(f'[JAKONI] fast balance lookup failed: {type(exc).__name__}')
        raise HTTPException(503, 'Баланс временно недоступен')
    if not row:
        raise HTTPException(404, 'Сначала открой бота и нажми /start')
    return {'balance_cents': int(row[0] or 0)}


@app.get('/api/me')
async def me(user=Depends(authorized_user)):
    uid = int(user['id'])

    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        await touch_app_user_profile(con, user)
        await ensure_profile_progress_schema(con)
        medals = await get_profile_medals(con, uid)
        await con.commit()

        cur = await con.execute(
            '''
            SELECT
                balance_cents,
                total_earned_cents,
                created_at,
                is_active
            FROM users
            WHERE user_id=?
            ''',
            (uid,)
        )

        row = await cur.fetchone()

        if not row:
            raise HTTPException(
                404,
                'Сначала открой бота и нажми /start'
            )

        bal, earned, created, active = row

        cur = await con.execute(
            '''
            SELECT COUNT(*)
            FROM users u
            JOIN app_user_profiles p ON p.user_id=u.user_id
            WHERE u.referrer_id=? AND p.last_seen_at>=?
            ''',
            (uid, time.time() - 3 * 86400)
        )

        refs = (await cur.fetchone())[0]
        cur = await con.execute('SELECT COUNT(*) FROM users WHERE referrer_id=?', (uid,))
        total_refs = (await cur.fetchone())[0]
        cur = await con.execute("SELECT COALESCE(SUM(ABS(amount_cents)),0) FROM ledger WHERE user_id=? AND (LOWER(reason) LIKE '%ref%' OR LOWER(reason) LIKE '%реф%')", (uid,))
        referral_earned = int((await cur.fetchone())[0] or 0)

        cur = await con.execute(
            '''
            SELECT COUNT(*)
            FROM orders
            WHERE user_id=?
            ''',
            (uid,)
        )

        orders = (await cur.fetchone())[0]

        cur = await con.execute(
            '''
            SELECT amount_cents, reason, created_at
            FROM ledger
            WHERE user_id=?
            ORDER BY id DESC
            LIMIT 10
            ''',
            (uid,)
        )

        hist = await cur.fetchall()

        cur = await con.execute(
            '''
            SELECT steam_trade_url, snow_enabled
            FROM user_settings
            WHERE user_id=?
            ''',
            (uid,)
        )

        st = await cur.fetchone()
        cur = await con.execute('SELECT telegram_notifications FROM user_settings WHERE user_id=?', (uid,))
        notify_row = await cur.fetchone()

    return {
        'id': uid,
        'is_admin': uid in {1001346082, 5281303052},
        'name': user.get('first_name', 'Участник'),
        'balance_cents': bal,
        'earned_cents': earned,
        'is_active': bool(active),
        'referrals': refs,
        'referrals_total': total_refs,
        'referral_earned_cents': referral_earned,
        'orders': orders,
        'steam_trade_url': st[0] if st else '',
        'snow_enabled': bool(st[1]) if st and len(st)>1 else True,
        'telegram_notifications': bool(notify_row[0]) if notify_row else False,
        'medals': medals,
        'referral_link': (
            f'https://t.me/{BOT_USERNAME}?start={uid}'
            if BOT_USERNAME else ''
        ),
        'history': [
            {
                'amount_cents': a,
                'reason': r,
                'created_at': d
            }
            for a, r, d in hist
        ]
    }


# =========================================================
# CASES
# =========================================================

# =========================================================
# TELEGRAM STARS PAYMENTS
# =========================================================

async def telegram_bot_api(method, payload):
    if not BOT_TOKEN:
        raise HTTPException(503, 'BOT_TOKEN не настроен на сервере')
    timeout = aiohttp.ClientTimeout(total=20, connect=7)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.post(f'https://api.telegram.org/bot{BOT_TOKEN}/{method}', json=payload) as resp:
            data = await resp.json(content_type=None)
            if resp.status != 200 or not data.get('ok'):
                raise HTTPException(502, f'Telegram API: {data.get("description", "ошибка запроса") }')
            return data.get('result')


@app.get('/api/payments/packages')
async def star_payment_packages(user=Depends(authorized_user)):
    return {'rate': '1 Telegram Star = 1.2 🌑', 'min_stars': TELEGRAM_STAR_MIN_DEPOSIT, 'max_stars': TELEGRAM_STAR_MAX_DEPOSIT, 'packages': [
        {'stars': n, 'credit_cents': n * TELEGRAM_STAR_RATE_NUM * 10,
         'credit': f'{n * TELEGRAM_STAR_RATE_NUM / TELEGRAM_STAR_RATE_DEN:.0f}'}
        for n in TELEGRAM_STAR_PACKAGES
    ]}



@app.get('/api/topup-promo/current')
async def current_topup_promo(user=Depends(authorized_user)):
    """Returns the shared +11% deposit code, rotated automatically every 12 hours."""
    now=time.time()
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        await ensure_profile_progress_schema(con)
        await con.execute('BEGIN IMMEDIATE')
        cur=await con.execute("SELECT id,code,percent,expires_at FROM app_topup_promos WHERE auto_generated=1 AND active=1 AND expires_at>? ORDER BY id DESC LIMIT 1",(now,))
        row=await cur.fetchone()
        if not row:
            await con.execute("UPDATE app_topup_promos SET active=0 WHERE auto_generated=1 AND active=1")
            percent=secrets.randbelow(13)+11
            code=f'JAKONI{percent}-'+secrets.token_hex(4).upper()
            expires=now+12*60*60
            await con.execute("INSERT INTO app_topup_promos(code,percent,max_uses,uses,active,expires_at,auto_generated) VALUES(?,?,1000000,0,1,?,1)",(code,percent,expires))
            await con.commit()
        else:
            code,percent,expires=row[1],int(row[2]),float(row[3])
    return {'ok':True,'code':code,'percent':percent,'expires_at':expires,'seconds_left':max(0,int(expires-now))}


@app.post('/api/payments/promo/preview')
async def preview_topup_promo(payload:dict, user=Depends(authorized_user)):
    uid=int(user['id'])
    code=str(payload.get('code','')).strip().upper()
    raw_stars=payload.get('stars',0)
    try:
        stars=int(raw_stars)
        if isinstance(raw_stars,bool) or str(raw_stars).strip() not in (str(stars),f'+{stars}'):
            raise ValueError
    except (TypeError,ValueError):
        raise HTTPException(400,'Сначала укажи целое количество Stars')
    if not TELEGRAM_STAR_MIN_DEPOSIT <= stars <= TELEGRAM_STAR_MAX_DEPOSIT:
        raise HTTPException(400,f'Сумма должна быть от {TELEGRAM_STAR_MIN_DEPOSIT} до {TELEGRAM_STAR_MAX_DEPOSIT} ⭐')
    if not re.fullmatch(r'[A-Z0-9_-]{3,64}',code):
        raise HTTPException(400,'Проверь промокод')
    base=stars * TELEGRAM_STAR_RATE_NUM * 10
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        await ensure_profile_progress_schema(con)
        cur=await con.execute("SELECT id,percent,max_uses,uses FROM app_topup_promos WHERE code=? AND active=1 AND (auto_generated=0 OR expires_at=0 OR expires_at>?)",(code,time.time()))
        row=await cur.fetchone()
        if not row: raise HTTPException(404,'Промокод не найден или отключён')
        if int(row[3])>=int(row[2]): raise HTTPException(409,'Лимит активаций промокода исчерпан')
        cur=await con.execute("SELECT 1 FROM app_topup_promo_redemptions WHERE promo_id=? AND user_id=?",(row[0],uid))
        if await cur.fetchone(): raise HTTPException(409,'Ты уже использовал этот промокод')
        percent=int(row[1])
    bonus=(base*percent)//100
    return {'ok':True,'code':code,'percent':percent,'base_credit_cents':base,
            'bonus_cents':bonus,'total_credit_cents':base+bonus,
            'total_credit':f'{(base+bonus)/100:.2f}'}


@app.get('/api/admin/topup-promocodes')
async def admin_topup_promocodes(user=Depends(authorized_user)):
    require_admin(user)
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        await ensure_profile_progress_schema(con)
        cur=await con.execute("SELECT id,code,percent,max_uses,uses,active FROM app_topup_promos ORDER BY id DESC")
        rows=await cur.fetchall()
    return {'promocodes':[{'id':r[0],'code':r[1],'percent':r[2],'max_uses':r[3],'uses':r[4],'active':bool(r[5])} for r in rows]}


@app.post('/api/admin/topup-promocodes')
async def admin_create_topup_promocode(payload:dict,user=Depends(authorized_user)):
    require_admin(user)
    code=str(payload.get('code','')).strip().upper()
    try:
        percent=int(payload.get('percent',0)); uses=int(payload.get('max_uses',0))
    except (TypeError,ValueError):
        raise HTTPException(400,'Проверь процент и лимит активаций')
    if not re.fullmatch(r'[A-Z0-9_-]{3,64}',code):
        raise HTTPException(400,'Код: A-Z, 0-9, _ или -, от 3 до 64 символов')
    if not 1 <= percent <= 100 or not 1 <= uses <= 1000000:
        raise HTTPException(400,'Процент должен быть 1–100%, лимит — 1–1 000 000')
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        await ensure_profile_progress_schema(con)
        try:
            await con.execute("INSERT INTO app_topup_promos(code,percent,max_uses) VALUES(?,?,?)",(code,percent,uses))
            await con.commit()
        except aiosqlite.IntegrityError:
            await con.rollback()
            raise HTTPException(409,'Такой промокод уже существует')
    return {'ok':True,'code':code,'percent':percent}


@app.patch('/api/admin/topup-promocodes/{promo_id}')
async def admin_toggle_topup_promocode(promo_id:int,payload:dict,user=Depends(authorized_user)):
    require_admin(user)
    active=1 if payload.get('active',False) else 0
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        await ensure_profile_progress_schema(con)
        cur=await con.execute("UPDATE app_topup_promos SET active=? WHERE id=?",(active,promo_id))
        await con.commit()
    if cur.rowcount != 1: raise HTTPException(404,'Промокод не найден')
    return {'ok':True}


@app.post('/api/payments/create-invoice')
async def create_star_invoice(payload: dict, user=Depends(authorized_user)):
    uid = int(user['id'])
    raw_stars = payload.get('stars', 0)
    try:
        if isinstance(raw_stars, bool) or str(raw_stars).strip() == '':
            raise ValueError
        stars = int(raw_stars)
        if str(raw_stars).strip() not in (str(stars), f'+{stars}'):
            raise ValueError
    except (TypeError, ValueError):
        raise HTTPException(400, 'Введи целое количество Telegram Stars')
    if stars < TELEGRAM_STAR_MIN_DEPOSIT or stars > TELEGRAM_STAR_MAX_DEPOSIT:
        raise HTTPException(400, f'Сумма должна быть от {TELEGRAM_STAR_MIN_DEPOSIT} до {TELEGRAM_STAR_MAX_DEPOSIT} ⭐')
    base_credit_cents = stars * TELEGRAM_STAR_RATE_NUM * 10
    promo_code = str(payload.get('promo_code','') or '').strip().upper()
    promo_id = 0
    promo_bonus_cents = 0
    credit_cents = base_credit_cents
    invoice_payload = f'jakoni-stars:{uid}:{stars}:{secrets.token_urlsafe(18)}'
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        await ensure_profile_progress_schema(con)
        if promo_code:
            await con.execute('BEGIN IMMEDIATE')
            cur=await con.execute("SELECT id,percent,max_uses,uses FROM app_topup_promos WHERE code=? AND active=1 AND (auto_generated=0 OR expires_at=0 OR expires_at>?)",(promo_code,time.time()))
            promo=await cur.fetchone()
            if not promo: raise HTTPException(404,'Промокод не найден или отключён')
            cur=await con.execute("SELECT COUNT(*) FROM star_payments WHERE promo_id=? AND status='pending' AND created_at>?",(promo[0],time.time()-1800))
            pending_count=int((await cur.fetchone())[0] or 0)
            if int(promo[3])+pending_count>=int(promo[2]): raise HTTPException(409,'Лимит активаций промокода исчерпан или все активации заняты')
            cur=await con.execute("SELECT 1 FROM star_payments WHERE promo_id=? AND user_id=? AND status='pending' AND created_at>?",(promo[0],uid,time.time()-1800))
            if await cur.fetchone(): raise HTTPException(409,'У тебя уже есть неоплаченный счёт с этим промокодом')
            cur=await con.execute("SELECT 1 FROM app_topup_promo_redemptions WHERE promo_id=? AND user_id=?",(promo[0],uid))
            if await cur.fetchone(): raise HTTPException(409,'Ты уже использовал этот промокод')
            promo_id=int(promo[0])
            promo_bonus_cents=(base_credit_cents*int(promo[1]))//100
            credit_cents += promo_bonus_cents
        await con.execute('''INSERT INTO star_payments(payload,user_id,stars,credit_cents,status,created_at,
            base_credit_cents,promo_id,promo_code,promo_bonus_cents)
            VALUES(?,?,?,?, 'pending', ?,?,?,?,?)''',
            (invoice_payload, uid, stars, credit_cents, time.time(), base_credit_cents, promo_id, promo_code, promo_bonus_cents))
        await con.commit()
    try:
        link = await telegram_bot_api('createInvoiceLink', {
            'title': f'Пополнение JAKONI UP · {stars} ⭐',
            'description': f'Зачисление {credit_cents / 100:.2f} 🌑 на игровой баланс (включая бонус промокода).',
            'payload': invoice_payload,
            'provider_token': '',
            'currency': 'XTR',
            'prices': [{'label': f'{stars} Telegram Stars', 'amount': stars}],
        })
    except Exception:
        async with aiosqlite.connect(DB_PATH, timeout=30) as con:
            await con.execute("UPDATE star_payments SET status='invoice_error' WHERE payload=? AND status='pending'", (invoice_payload,))
            await con.commit()
        raise
    return {'ok': True, 'invoice_url': link, 'stars': stars, 'credit_cents': credit_cents,
            'credit': f'{credit_cents / 100:.2f}'}


async def process_star_successful_payment(message):
    user_obj = message.get('from') or {}
    payment = message.get('successful_payment') or {}
    try:
        uid = int(user_obj.get('id', 0))
        stars = int(payment.get('total_amount', 0))
        payload = str(payment.get('invoice_payload') or '')
        charge_id = str(payment.get('telegram_payment_charge_id') or '')
        provider_id = str(payment.get('provider_payment_charge_id') or '')
    except (TypeError, ValueError):
        return
    if not uid or not charge_id or payment.get('currency') != 'XTR':
        return
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        await con.execute('BEGIN IMMEDIATE')
        cur = await con.execute('SELECT user_id,stars,credit_cents,status FROM star_payments WHERE payload=?', (payload,))
        row = await cur.fetchone()
        if not row or int(row[0]) != uid or int(row[1]) != stars or row[3] != 'pending':
            await con.rollback()
            print('[JAKONI] rejected Telegram Stars payment: payload/user/amount/status mismatch')
            return
        cur = await con.execute('SELECT 1 FROM star_payments WHERE telegram_charge_id=?', (charge_id,))
        if await cur.fetchone():
            await con.rollback()
            return
        credit = int(row[2])
        cur = await con.execute('SELECT promo_id,promo_bonus_cents FROM star_payments WHERE payload=?',(payload,))
        promo_row=await cur.fetchone()
        cur = await con.execute('UPDATE users SET balance_cents=balance_cents+? WHERE user_id=? AND is_active=1', (credit, uid))
        if cur.rowcount != 1:
            await con.rollback()
            print(f'[JAKONI] payment user {uid} missing/inactive; payment requires review')
            return
        now = time.time()
        await con.execute("UPDATE star_payments SET status='paid',telegram_charge_id=?,provider_charge_id=?,paid_at=? WHERE payload=?", (charge_id, provider_id, now, payload))
        if promo_row and int(promo_row[0] or 0):
            await con.execute("INSERT OR IGNORE INTO app_topup_promo_redemptions(promo_id,user_id,payment_payload,bonus_cents,redeemed_at) VALUES(?,?,?,?,?)",(int(promo_row[0]),uid,payload,int(promo_row[1] or 0),now))
            await con.execute("UPDATE app_topup_promos SET uses=uses+1 WHERE id=?",(int(promo_row[0]),))
        await con.execute('INSERT INTO ledger(user_id,amount_cents,reason) VALUES(?,?,?)', (uid, credit, f'TELEGRAM STARS · {stars} ⭐'))
        await con.execute("INSERT INTO economy_events(user_id,event_type,amount_cents,details_json,created_at) VALUES(?,?,?,?,?)", (uid, 'telegram_stars_deposit', credit, json.dumps({'stars':stars,'rate':'1.2','charge_id':charge_id}, ensure_ascii=False), now))
        # 10% referral cashback from each confirmed Stars deposit; payment payload is the idempotency key.
        cur = await con.execute('SELECT referrer_id FROM users WHERE user_id=?', (uid,))
        ref_row = await cur.fetchone()
        referrer_id = int(ref_row[0] or 0) if ref_row else 0
        if referrer_id and referrer_id != uid:
            referral_reward = max(0, int(credit * 0.10))
            if referral_reward:
                reward_cur = await con.execute('INSERT OR IGNORE INTO app_referral_deposit_rewards(payment_payload,referrer_id,referred_user_id,deposit_cents,reward_cents,created_at) VALUES(?,?,?,?,?,?)', (payload,referrer_id,uid,credit,referral_reward,now))
                if reward_cur.rowcount == 1:
                    await con.execute('INSERT INTO app_referral_wallets(user_id,balance_cents,earned_cents,updated_at) VALUES(?,?,?,?) ON CONFLICT(user_id) DO UPDATE SET balance_cents=balance_cents+excluded.balance_cents,earned_cents=earned_cents+excluded.earned_cents,updated_at=excluded.updated_at', (referrer_id,referral_reward,referral_reward,now))
                    await con.execute('INSERT INTO app_referral_wallet_transactions(user_id,kind,amount_cents,referred_user_id,payment_payload,created_at) VALUES(?,?,?,?,?,?)', (referrer_id,'deposit_reward',referral_reward,uid,payload,now))
                    await con.execute('INSERT INTO ledger(user_id,amount_cents,reason) VALUES(?,?,?)', (referrer_id,referral_reward,'Реферальный бонус 10% за пополнение друга'))
        await con.execute("INSERT INTO star_payment_events(user_id,event_type,stars,amount_cents,telegram_charge_id,details_json,created_at) VALUES(?,?,?,?,?,?,?)", (uid, 'successful_payment', stars, credit, charge_id, json.dumps({'payload':payload,'provider_charge_id':provider_id}, ensure_ascii=False), now))
        await con.commit()
    try:
        await telegram_bot_api('sendMessage', {'chat_id': uid, 'text': f'✅ Оплата получена! На баланс JAKONI UP зачислено {credit / 100:.2f} 🌑 за {stars} ⭐.'})
    except Exception as exc:
        print(f'[JAKONI] could not notify user about Stars payment: {type(exc).__name__}')


async def process_star_pre_checkout(query):
    qid = str(query.get('id') or '')
    sender = query.get('from') or {}
    payload = str(query.get('invoice_payload') or '')
    try:
        uid = int(sender.get('id', 0)); stars = int(query.get('total_amount', 0))
    except (TypeError, ValueError):
        return
    valid = (query.get('currency') == 'XTR' and TELEGRAM_STAR_MIN_DEPOSIT <= stars <= TELEGRAM_STAR_MAX_DEPOSIT)
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        cur = await con.execute("SELECT 1 FROM star_payments WHERE payload=? AND user_id=? AND stars=? AND status='pending'", (payload, uid, stars))
        valid = valid and bool(await cur.fetchone())
    answer = {'pre_checkout_query_id': qid, 'ok': bool(valid)}
    if not valid:
        answer['error_message'] = 'Счёт недействителен. Создай новый запрос на пополнение.'
    await telegram_bot_api('answerPreCheckoutQuery', answer)


@app.post('/telegram/webhook')
async def telegram_payment_webhook(update: dict, x_telegram_bot_api_secret_token: str = Header(default='')):
    # Configure Telegram setWebhook with secret_token=TELEGRAM_WEBHOOK_SECRET.
    if not TELEGRAM_WEBHOOK_SECRET or not hmac.compare_digest(x_telegram_bot_api_secret_token, TELEGRAM_WEBHOOK_SECRET):
        raise HTTPException(403, 'Forbidden')
    if update.get('pre_checkout_query'):
        await process_star_pre_checkout(update['pre_checkout_query'])
    message = update.get('message') or update.get('edited_message') or {}
    if message.get('successful_payment'):
        await process_star_successful_payment(message)
    refunded = message.get('refunded_payment')
    if refunded and refunded.get('currency') == 'XTR':
        charge_id = str(refunded.get('telegram_payment_charge_id') or '')
        refund_stars = int(refunded.get('total_amount') or 0)
        async with aiosqlite.connect(DB_PATH, timeout=30) as con:
            await con.execute('BEGIN IMMEDIATE')
            cur = await con.execute("SELECT user_id,stars,credit_cents,status FROM star_payments WHERE telegram_charge_id=?", (charge_id,))
            row = await cur.fetchone()
            if row and row[3] == 'paid' and int(row[1]) == refund_stars:
                uid, stars, credit, _ = row
                # Keep the ledger balanced and reflect refunds as a debit; negative balances
                # are allowed to make the refunded amount unavailable if it was already spent.
                await con.execute('UPDATE users SET balance_cents=balance_cents-? WHERE user_id=?', (credit, uid))
                await con.execute("UPDATE star_payments SET status='refunded',refunded_at=? WHERE telegram_charge_id=?", (time.time(), charge_id))
                await con.execute('INSERT INTO ledger(user_id,amount_cents,reason) VALUES(?,?,?)', (uid, -credit, f'ВОЗВРАТ TELEGRAM STARS · {stars} ⭐'))
                await con.execute("INSERT INTO economy_events(user_id,event_type,amount_cents,details_json,created_at) VALUES(?,?,?,?,?)", (uid, 'telegram_stars_refund', -credit, json.dumps({'stars':stars,'charge_id':charge_id}), time.time()))
            await con.commit()
    return {'ok': True}


async def battle_expiry_worker():
    while True:
        try:
            now=time.time()
            async with aiosqlite.connect(DB_PATH, timeout=30) as con:
                await con.execute('BEGIN IMMEDIATE')
                cur=await con.execute("SELECT id FROM battles WHERE status='waiting' AND expires_at<=?",(now,))
                ids=[int(row[0]) for row in await cur.fetchall()]
                for bid in ids:
                    cur=await con.execute("UPDATE battles SET status='refunded',finished_at=? WHERE id=? AND status='waiting' AND expires_at<=?",(now,bid,now))
                    if not cur.rowcount: continue
                    cur=await con.execute("SELECT user_id,stake_cents FROM battle_players WHERE battle_id=? AND is_bot=0",(bid,))
                    for uid,stake in await cur.fetchall():
                        await con.execute('UPDATE users SET balance_cents=balance_cents+? WHERE user_id=?',(stake,uid))
                        await con.execute('INSERT INTO game_actions(user_id,game,amount,detail) VALUES(?,?,?,?)',(uid,'battle_refund',stake,json.dumps({'battle_id':bid,'reason':'room_timeout'},ensure_ascii=False)))
                await con.commit()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            print('battle expiry worker:',exc)
        await asyncio.sleep(30)



# =========================================================
# CASE BUILDER — persistent custom cases and complete CS2 item catalogue
# =========================================================
_CASE_BUILDER_CATALOG_CACHE = {}
_CASE_BUILDER_CATALOG_AT = 0.0
_CASE_BUILDER_CATALOG_LOCK = asyncio.Lock()

async def ensure_case_builder_schema():
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        await con.execute("""CREATE TABLE IF NOT EXISTS custom_cases (
            id TEXT PRIMARY KEY, payload TEXT NOT NULL, created_at REAL NOT NULL,
            updated_at REAL NOT NULL)""")
        await con.commit()

async def load_custom_cases():
    """Merge persistent admin-created cases into the existing live case list."""
    await ensure_case_builder_schema()
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        cur = await con.execute("SELECT payload FROM custom_cases ORDER BY created_at ASC")
        rows = await cur.fetchall()
    custom = []
    for (raw,) in rows:
        try:
            item = json.loads(raw)
            if isinstance(item, dict) and item.get('id','').startswith('custom_'):
                custom.append(item)
        except Exception:
            continue
    global CASES
    CASES[:] = [c for c in CASES if not str(c.get('id','')).startswith('custom_')]
    CASES.extend(custom)
    return custom

@app.get('/api/admin/case-builder/catalog')
async def admin_case_builder_catalog(category: str = 'all', q: str = '', limit: int = 250, user=Depends(authorized_user)):
    require_admin(user)
    global _CASE_BUILDER_CATALOG_CACHE, _CASE_BUILDER_CATALOG_AT
    now = time.time()
    if not _CASE_BUILDER_CATALOG_CACHE or now - _CASE_BUILDER_CATALOG_AT > IMAGE_CACHE_TTL:
        async with _CASE_BUILDER_CATALOG_LOCK:
            if not _CASE_BUILDER_CATALOG_CACHE or time.time() - _CASE_BUILDER_CATALOG_AT > IMAGE_CACHE_TTL:
                feeds = {
                    'skins': 'skins.json', 'stickers': 'stickers.json', 'agents': 'agents.json',
                    'knives_gloves': 'skins.json', 'patches': 'patches.json',
                    'collectibles': 'collectibles.json'
                }
                merged = {}
                timeout = aiohttp.ClientTimeout(total=90, connect=12, sock_read=30)
                async with aiohttp.ClientSession(timeout=timeout, headers={'User-Agent':'JAKONI-UP/CaseBuilder'}) as session:
                    for cat, filename in feeds.items():
                        if cat in ('skins','knives_gloves') and filename == 'skins.json' and 'skins' in merged:
                            continue
                        url = f'https://raw.githubusercontent.com/ByMykel/CSGO-API/main/public/api/en/{filename}'
                        try:
                            async with session.get(url) as resp:
                                if resp.status != 200: continue
                                payload = await resp.json(content_type=None)
                            if not isinstance(payload, list): continue
                            for row in payload:
                                if not isinstance(row, dict): continue
                                name = str(row.get('market_hash_name') or row.get('name') or '').strip()
                                image = str(row.get('image') or '').strip()
                                if not name or not image.startswith('https://'): continue
                                rarity = row.get('rarity') or {}
                                if isinstance(rarity, dict): rarity = rarity.get('name','')
                                kind = cat
                                if cat == 'skins':
                                    weapon = row.get('weapon') or {}
                                    wname = str(weapon.get('name') if isinstance(weapon,dict) else weapon)
                                    if 'knife' in wname.lower() or 'glove' in wname.lower(): kind='knives_gloves'
                                    else: kind='skins'
                                merged.setdefault(kind, []).append({
                                    'id':str(row.get('id') or normalize_skin_image_name(name)),
                                    'name':name, 'image':image, 'rarity':str(rarity or ''),
                                    'kind':kind
                                })
                        except Exception as exc:
                            print(f'[CASE_BUILDER_CATALOG] {filename}: {type(exc).__name__}: {exc}')
                for key in ('skins','knives_gloves','stickers','agents','patches','collectibles'):
                    merged.setdefault(key, [])
                _CASE_BUILDER_CATALOG_CACHE = merged
                _CASE_BUILDER_CATALOG_AT = time.time()
                # Populate shared image map so selected agents/stickers resolve
                # identically in case detail, roulette and drop feed.
                for records in merged.values():
                    for row in records:
                        k = normalize_skin_image_name(row['name'])
                        if k: _catalog_images[k] = row['image']
    allowed = {'all':None,'skins':'skins','knives_gloves':'knives_gloves','stickers':'stickers','agents':'agents','patches':'patches','collectibles':'collectibles'}
    selected = allowed.get(category, None)
    records = []
    for key, items in _CASE_BUILDER_CATALOG_CACHE.items():
        if selected and key != selected: continue
        records.extend(items)
    query = normalize_skin_image_name(q)
    if query:
        records = [x for x in records if query in normalize_skin_image_name(x['name'])]
    records.sort(key=lambda x:x['name'].casefold())
    limit = max(1,min(500,int(limit or 250)))
    return {'items':records[:limit], 'total':len(records), 'categories':{k:len(v) for k,v in _CASE_BUILDER_CATALOG_CACHE.items()}}

@app.get('/api/admin/case-builder/cases')
async def admin_case_builder_cases(user=Depends(authorized_user)):
    require_admin(user)
    custom = await load_custom_cases()
    builtins = [dict(c, builtin=True) for c in CASES if not str(c.get('id','')).startswith('custom_')]
    return {'cases':builtins + [dict(c, builtin=False) for c in custom]}

@app.post('/api/admin/case-builder/cases')
async def admin_case_builder_save(payload: dict, user=Depends(authorized_user)):
    require_admin(user)
    await ensure_case_builder_schema()
    case_id = str(payload.get('id') or '').strip()
    if not case_id:
        case_id = 'custom_' + secrets.token_hex(6)
    builtin_ids = {str(c.get('id')) for c in _CASES_BASELINE}
    if case_id not in builtin_ids and not re.fullmatch(r'custom_[a-f0-9]{6,24}',case_id):
        raise HTTPException(400,'Некорректный ID кейса')
    name = re.sub(r'\s+',' ',str(payload.get('name') or '').strip())[:64]
    if not name: raise HTTPException(400,'Укажи название кейса')
    try:
        price = int(payload.get('price_cents',0))
    except Exception: raise HTTPException(400,'Некорректная цена')
    if not 0 <= price <= 100000000: raise HTTPException(400,'Цена вне допустимого диапазона')
    incoming = payload.get('items')
    if not isinstance(incoming,list) or not incoming: raise HTTPException(400,'Добавь хотя бы один предмет')
    items=[]
    for row in incoming[:300]:
        if not isinstance(row,dict): continue
        item_name=str(row.get('name') or '').strip()[:180]
        kind=str(row.get('kind') or 'Other')[:32]
        value=int(row.get('value_cents') or 0)
        if not item_name or value < 0: continue
        # The catalog item ID/name is retained exactly; this is also the resolver key.
        items.append((item_name,kind,value,value))
    if not items: raise HTTPException(400,'Нет корректных предметов')
    cover = str(payload.get('case_image_url') or '').strip()[:1000]
    if cover and not (cover.startswith('https://') or cover.startswith('/static/')):
        raise HTTPException(400,'Обложка должна быть HTTPS-ссылкой или локальным файлом')
    previous = next((c for c in _CASES_BASELINE if c['id']==case_id), {})
    try: display_order = max(1, min(999, int(payload.get('display_order', previous.get('display_order', 999)))))
    except Exception: display_order = int(previous.get('display_order', 999) or 999)
    border_style = str(payload.get('border_style', previous.get('border_style', 'purple')))
    if border_style not in ('none','purple','red','green','orange','blue'): border_style = 'purple'
    case = {'id':case_id,'name':name.upper(),'emoji':str(payload.get('emoji') or previous.get('emoji') or '🎁'),
            'case_market_name':str(previous.get('case_market_name') or ''),
            'case_image_url':cover or previous.get('case_image_url',''),
            'price':price,'lo':min(x[2] for x in items),
            'hi':max(x[3] for x in items),'color':str(payload.get('color') or previous.get('color') or '#8065ff')[:16],
            'display_order':display_order, 'is_hit':bool(payload.get('is_hit', previous.get('is_hit', False))),
            'border_style':border_style,
            'items':items,'is_custom':case_id.startswith('custom_')}
    now=time.time()
    async with aiosqlite.connect(DB_PATH,timeout=30) as con:
        await con.execute('INSERT INTO custom_cases(id,payload,created_at,updated_at) VALUES(?,?,?,?) ON CONFLICT(id) DO UPDATE SET payload=excluded.payload,updated_at=excluded.updated_at',
                          (case_id,json.dumps(case,ensure_ascii=False),now,now))
        await con.commit()
    await load_custom_cases()
    return {'ok':True,'case':case}

@app.delete('/api/admin/case-builder/cases/{case_id}')
async def admin_case_builder_delete(case_id: str, user=Depends(authorized_user)):
    require_admin(user)
    if not case_id.startswith('custom_'): raise HTTPException(400,'Стандартные кейсы нельзя удалить')
    async with aiosqlite.connect(DB_PATH,timeout=30) as con:
        await con.execute('DELETE FROM custom_cases WHERE id=?',(case_id,))
        await con.commit()
    await load_custom_cases()
    return {'ok':True}

@app.post('/api/admin/case-builder/upload-cover')
async def admin_case_builder_upload_cover(payload: dict, user=Depends(authorized_user)):
    require_admin(user)
    data=str(payload.get('data') or '')
    if ',' in data: data=data.split(',',1)[1]
    try: raw=base64.b64decode(data,validate=True)
    except Exception: raise HTTPException(400,'Некорректное изображение')
    if len(raw)>5*1024*1024: raise HTTPException(413,'Максимальный размер обложки — 5 МБ')
    ext=str(payload.get('ext') or 'png').lower()
    if ext not in ('png','jpg','jpeg','webp'): raise HTTPException(400,'Формат: PNG, JPG или WEBP')
    folder=WEB_DIR/'assets'/'cases'/'custom'
    folder.mkdir(parents=True,exist_ok=True)
    filename='case-'+secrets.token_hex(8)+'.'+('jpg' if ext=='jpeg' else ext)
    (folder/filename).write_bytes(raw)
    return {'ok':True,'url':'/static/assets/cases/custom/'+filename}

@app.get('/api/admin/case-builder/image-check')
async def admin_case_builder_image_check(name: str, user=Depends(authorized_user)):
    require_admin(user)
    url=await get_catalog_image(name)
    return {'name':name,'image_url':url,'found':bool(url)}


@app.on_event('startup')
async def start_battle_expiry_worker():
    global _battle_expiry_task
    if globals().get('_battle_expiry_task') is None or _battle_expiry_task.done():
        _battle_expiry_task=asyncio.create_task(battle_expiry_worker())


# =========================================================
# JAKONI ARENA: BATTLES / SAFE / EVENTS
# =========================================================

BATTLE_COMMISSION_BPS = 700
SAFE_ATTEMPT_PRICE_CENTS = 100       # 1.00 🌑
SAFE_WIN_CHANCE_BPS = 800            # 8% transparent win chance
SAFE_REWARD_CENTS = 1000             # 10.00 🌑
SAFE_COOLDOWN_SECONDS = 60
BATTLE_ROOM_TTL_SECONDS = 1800


def _battle_case(case_id):
    return next((c for c in CASES if c['id'] == case_id), None)


async def _finish_battle(con, battle_id):
    cur = await con.execute("""SELECT id,case_id,case_price_cents,max_players,rounds,status,pot_cents
        FROM battles WHERE id=?""", (battle_id,))
    b = await cur.fetchone()
    if not b or b[5] != 'waiting':
        return None
    cur = await con.execute("""SELECT user_id,display_name,stake_cents,is_bot FROM battle_players
        WHERE battle_id=? ORDER BY joined_at,id""", (battle_id,))
    players = await cur.fetchall()
    if len(players) != int(b[3]):
        return None
    case = _battle_case(b[1])
    if not case:
        raise HTTPException(400, 'Кейс батла больше не существует')

    results = []
    for uid, name, stake, is_bot in players:
        drops = []
        score = 0
        for _ in range(int(b[4])):
            drop = pick_item(case)
            value = int(drop.get('value', 0))
            exact_hash = market_hash_name(drop['name'], drop.get('kind', ''))
            image = await get_catalog_image(exact_hash)
            if not image:
                image = '/api/skin-image?name=' + quote(exact_hash, safe='')
            item = {'name': drop['name'], 'kind': drop.get('kind', ''),
                    'market_hash_name': exact_hash, 'value_cents': value, 'image_url': image}
            score += value
            drops.append(item)
        results.append({'user_id': int(uid), 'name': name or ('JAKONI BOT' if is_bot else 'Игрок'),
                        'is_bot': bool(is_bot), 'score_cents': score, 'items': drops})
        await con.execute('UPDATE battle_players SET score_cents=?,items_json=? WHERE battle_id=? AND user_id=?',
            (score, json.dumps(drops, ensure_ascii=False), battle_id, uid))

    top = max(x['score_cents'] for x in results)
    winners = [x for x in results if x['score_cents'] == top]
    # The winner receives skins only. The battle bank is never credited to a user's balance.
    human_winners = [w for w in winners if not w['is_bot']]
    if human_winners:
        all_drops = [item for player in results for item in player['items']]
        for index, item in enumerate(all_drops):
            recipient = int(human_winners[index % len(human_winners)]['user_id'])
            await con.execute('''INSERT INTO user_inventory(user_id,item_name,item_image,value_cents,status,source)
                VALUES(?,?,?,?,?,?)''', (recipient, item['name'], item.get('image_url', ''),
                int(item['value_cents']), 'available', f'battle:{battle_id}'))

    pot = int(b[6])
    result = {'players': results, 'winner_ids': [x['user_id'] for x in winners],
              'pot_cents': pot, 'fee_cents': 0, 'payout_cents': 0,
              'prize_type': 'skins_only', 'commission_percent': 0}
    reveal_started = time.time()
    await con.execute('''UPDATE battles SET status='revealing',finished_at=?,reveal_started_at=?,winner_ids_json=?,
        fee_cents=0,payout_cents=0,result_json=? WHERE id=?''',
        (reveal_started, reveal_started, json.dumps(result['winner_ids']),
         json.dumps(result, ensure_ascii=False), battle_id))
    return result

@app.get('/api/battles')
async def list_battles(user=Depends(authorized_user)):
    uid=int(user['id']); now=time.time()
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        # Finalize reveals even if participants closed the room modal before the animation ended.
        await con.execute("UPDATE battles SET status='finished' WHERE status='revealing' AND reveal_started_at>0 AND reveal_started_at + 3.0 + rounds*3.0 + 1.0 <= ?", (now,))
        # Expired rooms are settled with a conditional status transition to prevent double refunds.
        cur=await con.execute("SELECT id FROM battles WHERE status='waiting' AND expires_at<=?",(now,))
        expired=[int(x[0]) for x in await cur.fetchall()]
        for bid in expired:
            await con.execute('BEGIN IMMEDIATE')
            cur=await con.execute("UPDATE battles SET status='refunded',finished_at=? WHERE id=? AND status='waiting' AND expires_at<=?",(now,bid,now))
            if cur.rowcount:
                cur=await con.execute("SELECT user_id,stake_cents FROM battle_players WHERE battle_id=? AND is_bot=0",(bid,))
                for puid,stake in await cur.fetchall():
                    await con.execute('UPDATE users SET balance_cents=balance_cents+? WHERE user_id=?',(stake,puid))
                    await con.execute("INSERT INTO game_actions(user_id,game,amount,detail) VALUES(?,?,?,?)",(puid,'battle_refund',stake,json.dumps({'battle_id':bid})))
            await con.commit()
        cur=await con.execute("SELECT id,creator_id,case_id,case_price_cents,max_players,rounds,status,created_at,expires_at,pot_cents FROM battles WHERE status='waiting' ORDER BY id DESC LIMIT 30")
        rows=await cur.fetchall(); rooms=[]
        for r in rows:
            pc=await con.execute('SELECT user_id,display_name,is_bot FROM battle_players WHERE battle_id=? ORDER BY joined_at,id',(r[0],))
            ps=await pc.fetchall()
            case_meta = _battle_case(r[2]) or {}
            rooms.append({'id':r[0],'creator_id':r[1],'case_id':r[2],
                'case_name':case_meta.get('name',r[2]),
                'case_image_url':case_meta.get('case_image_url',''),
                'case_emoji':case_meta.get('emoji','🎁'),
                'case_price_cents':r[3],'max_players':r[4],'rounds':r[5],'status':r[6],
                'created_at':r[7],'expires_at':r[8],'players':[{'user_id':x[0],'name':x[1],'is_bot':bool(x[2])} for x in ps],
                'players_count':len(ps),'joined':any(int(x[0])==uid for x in ps),'pot_cents':r[9]})
        cur=await con.execute("SELECT b.id,b.case_id,b.max_players,b.rounds,b.pot_cents,b.fee_cents,b.payout_cents,b.result_json,b.finished_at FROM battles b JOIN battle_players p ON p.battle_id=b.id WHERE p.user_id=? AND b.status='finished' ORDER BY b.id DESC LIMIT 10",(uid,))
        history=[]
        for r in await cur.fetchall():
            try: result=json.loads(r[7] or '{}')
            except Exception: result={}
            case_meta = _battle_case(r[1]) or {}
            history.append({'id':r[0],'case_id':r[1],
                'case_name':case_meta.get('name',r[1]),
                'case_image_url':case_meta.get('case_image_url',''),
                'case_emoji':case_meta.get('emoji','🎁'),
                'case_price_cents':case_meta.get('price',0),
                'max_players':r[2],'rounds':r[3],
                'pot_cents':r[4],'fee_cents':r[5],'payout_cents':r[6],'result':result,'finished_at':r[8]})
    return {'rooms':rooms,'history':history,'commission_percent':7,'room_ttl_seconds':BATTLE_ROOM_TTL_SECONDS}


@app.get('/api/battles/{battle_id}')
async def get_battle_room(battle_id:int,user=Depends(authorized_user)):
    """Return a single battle room for its waiting screen and result view."""
    uid=int(user['id'])
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        cur=await con.execute("""SELECT id,creator_id,case_id,case_price_cents,max_players,rounds,status,
            created_at,expires_at,pot_cents,fee_cents,payout_cents,result_json,reveal_started_at
            FROM battles WHERE id=?""",(battle_id,))
        b=await cur.fetchone()
        if not b:
            raise HTTPException(404,'Комната батла не найдена')
        # The reveal sequence is the same on every participant's device.
        if b[6] == 'revealing':
            reveal_seconds = 3.0 + int(b[5]) * 3.0 + 1.0
            if time.time() >= float(b[13] or b[7]) + reveal_seconds:
                await con.execute("UPDATE battles SET status='finished' WHERE id=? AND status='revealing'",(battle_id,))
                await con.commit()
                b = list(b); b[6] = 'finished'; b = tuple(b)
        cur=await con.execute("""SELECT user_id,display_name,stake_cents,score_cents,items_json,is_bot
            FROM battle_players WHERE battle_id=? ORDER BY joined_at,id""",(battle_id,))
        rows=await cur.fetchall()
    case=_battle_case(b[2]) or {}
    case_items = []
    for case_item in (case.get('items') or []):
        item_name = str(case_item[0])
        item_kind = str(case_item[1] or '')
        exact_hash = market_hash_name(item_name, item_kind)
        case_items.append({'name': item_name, 'market_hash_name': exact_hash,
                           'image_url': '/api/skin-image?name=' + quote(exact_hash, safe='')})
    players=[]
    for row in rows:
        try: items=json.loads(row[4] or '[]')
        except Exception: items=[]
        players.append({'user_id':int(row[0]),'name':row[1] or 'Игрок','stake_cents':int(row[2]),
            'score_cents':int(row[3]),'items':items,'is_bot':bool(row[5]),'is_me':int(row[0])==uid})
    try: result=json.loads(b[12] or '{}')
    except Exception: result={}
    return {'id':b[0],'creator_id':b[1],'case_id':b[2],'case_name':case.get('name',b[2]),
        'case_image_url':case.get('case_image_url',''),'case_emoji':case.get('emoji','🎁'),
        'case_price_cents':int(b[3]),'max_players':int(b[4]),'rounds':int(b[5]),'status':b[6],
        'created_at':b[7],'expires_at':b[8],'pot_cents':int(b[9]),'fee_cents':int(b[10]),
        'payout_cents':int(b[11]),'players':players,'result':result,'commission_percent':7,
        'reveal_started_at':float(b[13] or 0),'reveal_duration_seconds':3.0+int(b[5])*3.0,'case_items':case_items}


@app.post('/api/battles/create')
async def create_battle(payload:dict,user=Depends(authorized_user)):
    uid=int(user['id']); case_id=str(payload.get('case_id','')); case=_battle_case(case_id)
    players=int(payload.get('players',2)); rounds=int(payload.get('rounds',1))
    if not case: raise HTTPException(400,'Выбери доступный платный кейс')
    if players not in (2,3,4): raise HTTPException(400,'В батле может быть 2, 3 или 4 игрока')
    if rounds not in (1,2,3): raise HTTPException(400,'Выбери от 1 до 3 раундов')
    stake=int(case['price'])*rounds; now=time.time()
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        await con.execute('BEGIN IMMEDIATE')
        cur=await con.execute('SELECT balance_cents FROM users WHERE user_id=? AND is_active=1',(uid,)); row=await cur.fetchone()
        if not row: await con.rollback(); raise HTTPException(404,'Пользователь не найден')
        if int(row[0])<stake: await con.rollback(); raise HTTPException(400,'Недостаточно средств для входа в батл')
        await con.execute('UPDATE users SET balance_cents=balance_cents-? WHERE user_id=?',(stake,uid))
        cur=await con.execute('INSERT INTO battles(creator_id,case_id,case_price_cents,max_players,rounds,status,created_at,expires_at,pot_cents) VALUES(?,?,?,?,? ,\'waiting\',?,?,?)',
            (uid,case_id,int(case['price']),players,rounds,now,now+BATTLE_ROOM_TTL_SECONDS,stake))
        bid=cur.lastrowid
        display=str(user.get('first_name') or 'Игрок')[:64]
        await con.execute('INSERT INTO battle_players(battle_id,user_id,display_name,stake_cents,joined_at) VALUES(?,?,?,?,?)',(bid,uid,display,stake,now))
        await con.execute("INSERT INTO game_actions(user_id,game,amount,detail) VALUES(?,?,?,?)",(uid,'battle_entry',-stake,json.dumps({'battle_id':bid,'case_id':case_id,'rounds':rounds})))
        await con.commit()
    return {'ok':True,'battle_id':bid,'stake_cents':stake,'balance_cents':int(row[0])-stake}


@app.post('/api/battles/{battle_id}/join')
async def join_battle(battle_id:int,payload:dict,user=Depends(authorized_user)):
    uid=int(user['id']); now=time.time()
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        await con.execute('BEGIN IMMEDIATE')
        cur=await con.execute("SELECT case_id,case_price_cents,max_players,rounds,status,expires_at,pot_cents FROM battles WHERE id=?",(battle_id,)); b=await cur.fetchone()
        if not b: await con.rollback(); raise HTTPException(404,'Батл не найден')
        if b[4]!='waiting' or float(b[5])<=now: await con.rollback(); raise HTTPException(409,'Комната уже закрыта')
        cur=await con.execute('SELECT COUNT(*) FROM battle_players WHERE battle_id=?',(battle_id,)); count=int((await cur.fetchone())[0])
        if count>=int(b[2]): await con.rollback(); raise HTTPException(409,'В батле уже нет мест')
        cur=await con.execute('SELECT 1 FROM battle_players WHERE battle_id=? AND user_id=?',(battle_id,uid))
        if await cur.fetchone(): await con.rollback(); raise HTTPException(409,'Ты уже в этой комнате')
        stake=int(b[1])*int(b[3])
        cur=await con.execute('SELECT balance_cents FROM users WHERE user_id=? AND is_active=1',(uid,)); bal=await cur.fetchone()
        if not bal or int(bal[0])<stake: await con.rollback(); raise HTTPException(400,'Недостаточно средств для входа в батл')
        await con.execute('UPDATE users SET balance_cents=balance_cents-? WHERE user_id=?',(stake,uid))
        await con.execute('INSERT INTO battle_players(battle_id,user_id,display_name,stake_cents,joined_at) VALUES(?,?,?,?,?)',
            (battle_id,uid,str(user.get('first_name') or 'Игрок')[:64],stake,now))
        await con.execute('UPDATE battles SET pot_cents=pot_cents+? WHERE id=?',(stake,battle_id))
        await con.execute("INSERT INTO game_actions(user_id,game,amount,detail) VALUES(?,?,?,?)",(uid,'battle_entry',-stake,json.dumps({'battle_id':battle_id,'case_id':b[0],'rounds':b[3]})))
        result=None
        if count+1==int(b[2]): result=await _finish_battle(con,battle_id)
        await con.commit()
    return {'ok':True,'battle_id':battle_id,'started':bool(result),'result':result,'balance_cents':int(bal[0])-stake}


@app.post('/api/battles/{battle_id}/add-bot')
async def add_bot_to_battle(battle_id: int, payload: dict = None, user=Depends(authorized_user)):
    """Creator fills a vacant paid-battle slot with a house bot; the bot adds no money to the pot."""
    uid = int(user['id'])
    now = time.time()
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        await con.execute('BEGIN IMMEDIATE')
        cur = await con.execute("""SELECT creator_id,case_price_cents,max_players,rounds,status,expires_at
            FROM battles WHERE id=?""", (battle_id,))
        battle = await cur.fetchone()
        if not battle:
            await con.rollback()
            raise HTTPException(404, 'Батл не найден')
        creator_id, case_price, max_players, rounds, status, expires_at = battle
        if int(creator_id) != uid:
            await con.rollback()
            raise HTTPException(403, 'Добавить бота может только создатель комнаты')
        if status != 'waiting' or float(expires_at) <= now:
            await con.rollback()
            raise HTTPException(409, 'Комната уже закрыта')
        cur = await con.execute('SELECT COUNT(*) FROM battle_players WHERE battle_id=?', (battle_id,))
        count = int((await cur.fetchone())[0])
        if count >= int(max_players):
            await con.rollback()
            raise HTTPException(409, 'Свободных мест больше нет')
        bot_uid = -((int(battle_id) * 10) + count + 1)
        stake = int(case_price) * int(rounds)
        await con.execute('''INSERT INTO battle_players
            (battle_id,user_id,display_name,stake_cents,joined_at,is_bot)
            VALUES(?,?,?,?,?,1)''', (battle_id, bot_uid, 'JAKONI BOT', stake, now))
        result = None
        if count + 1 == int(max_players):
            result = await _finish_battle(con, battle_id)
        await con.commit()
    return {'ok': True, 'battle_id': battle_id, 'started': bool(result), 'result': result}


@app.post('/api/battles/bot-practice')
async def battle_bot_practice(payload:dict,user=Depends(authorized_user)):
    # Bot matches are explicitly free practice: no balance is charged and no prize is credited.
    uid=int(user['id']); case=_battle_case(str(payload.get('case_id','starter')))
    rounds=int(payload.get('rounds',1))
    if not case or rounds not in (1,2,3): raise HTTPException(400,'Некорректные параметры тренировки')
    me=[]; bot=[]
    for _ in range(rounds):
        a=pick_item(case); b=pick_item(case)
        me.append({'name':a['name'],'value_cents':int(a.get('value',0))})
        bot.append({'name':b['name'],'value_cents':int(b.get('value',0))})
    score=sum(x['value_cents'] for x in me); bot_score=sum(x['value_cents'] for x in bot)
    return {'ok':True,'practice':True,'stake_cents':0,'me':me,'bot':bot,'my_score_cents':score,'bot_score_cents':bot_score,'winner':'you' if score>bot_score else 'bot' if bot_score>score else 'draw'}


@app.get('/api/safe')
async def safe_status(user=Depends(authorized_user)):
    uid=int(user['id']); now=time.time()
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        cur=await con.execute('SELECT last_attempt_at,attempts,wins FROM safe_attempts WHERE user_id=?',(uid,)); r=await cur.fetchone()
    last=float(r[0]) if r else 0
    return {'attempt_price_cents':SAFE_ATTEMPT_PRICE_CENTS,'reward_cents':SAFE_REWARD_CENTS,
        'win_chance_percent':SAFE_WIN_CHANCE_BPS/100,'cooldown_seconds':SAFE_COOLDOWN_SECONDS,
        'remaining_seconds':max(0,int(last+SAFE_COOLDOWN_SECONDS-now)),
        'attempts':int(r[1]) if r else 0,'wins':int(r[2]) if r else 0}


@app.post('/api/safe/attempt')
async def safe_attempt(payload:dict,user=Depends(authorized_user)):
    uid=int(user['id']); now=time.time()
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        await con.execute('BEGIN IMMEDIATE')
        cur=await con.execute('SELECT last_attempt_at,attempts,wins FROM safe_attempts WHERE user_id=?',(uid,)); r=await cur.fetchone()
        if r and now-float(r[0])<SAFE_COOLDOWN_SECONDS:
            await con.rollback(); raise HTTPException(429,f"Следующая попытка через {int(SAFE_COOLDOWN_SECONDS-(now-float(r[0])))} сек.")
        cur=await con.execute('SELECT balance_cents FROM users WHERE user_id=? AND is_active=1',(uid,)); bal=await cur.fetchone()
        if not bal or int(bal[0])<SAFE_ATTEMPT_PRICE_CENTS: await con.rollback(); raise HTTPException(400,'Недостаточно средств для попытки')
        win=secrets.randbelow(10000)<SAFE_WIN_CHANCE_BPS
        reward=SAFE_REWARD_CENTS if win else 0
        await con.execute('UPDATE users SET balance_cents=balance_cents-?+?,total_earned_cents=total_earned_cents+? WHERE user_id=?',
            (SAFE_ATTEMPT_PRICE_CENTS,reward,reward,uid))
        await con.execute('''INSERT INTO safe_attempts(user_id,last_attempt_at,attempts,wins) VALUES(?,?,1,?)
            ON CONFLICT(user_id) DO UPDATE SET last_attempt_at=excluded.last_attempt_at,attempts=safe_attempts.attempts+1,wins=safe_attempts.wins+excluded.wins''',(uid,now,int(win)))
        await con.execute('INSERT INTO game_actions(user_id,game,amount,detail) VALUES(?,?,?,?)',
            (uid,'safe',reward-SAFE_ATTEMPT_PRICE_CENTS,json.dumps({'win':win,'reward_cents':reward,'attempt_price_cents':SAFE_ATTEMPT_PRICE_CENTS},ensure_ascii=False)))
        await con.commit()
    return {'ok':True,'win':win,'reward_cents':reward,'attempt_price_cents':SAFE_ATTEMPT_PRICE_CENTS,
        'balance_cents':int(bal[0])-SAFE_ATTEMPT_PRICE_CENTS+reward,'remaining_seconds':SAFE_COOLDOWN_SECONDS}


@app.get('/api/events')
async def list_events(user=Depends(authorized_user)):
    uid=int(user['id']); now=time.time()
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        cur=await con.execute('SELECT id,title,description,starts_at,ends_at,reward_cents,max_winners FROM app_events WHERE active=1 AND ends_at>? ORDER BY starts_at',(now,))
        rows=await cur.fetchall(); out=[]
        for r in rows:
            pc=await con.execute('SELECT COUNT(*) FROM app_event_participants WHERE event_id=?',(r[0],)); count=int((await pc.fetchone())[0])
            pc=await con.execute('SELECT 1 FROM app_event_participants WHERE event_id=? AND user_id=?',(r[0],uid)); joined=bool(await pc.fetchone())
            out.append({'id':r[0],'title':r[1],'description':r[2],'starts_at':r[3],'ends_at':r[4],
                'reward_cents':r[5],'max_winners':r[6],'participants':count,'joined':joined,'active':r[3]<=now})
    return {'events':out}


@app.post('/api/events/{event_id}/join')
async def join_event(event_id:int,user=Depends(authorized_user)):
    uid=int(user['id']); now=time.time()
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        cur=await con.execute('SELECT starts_at,ends_at,active FROM app_events WHERE id=?',(event_id,)); e=await cur.fetchone()
        if not e or not e[2] or now<float(e[0]) or now>=float(e[1]): raise HTTPException(404,'Событие сейчас недоступно')
        await con.execute('INSERT OR IGNORE INTO app_event_participants(event_id,user_id,joined_at) VALUES(?,?,?)',(event_id,uid,now))
        await con.commit()
    return {'ok':True,'joined':True}


@app.get('/api/events/{event_id}/leaderboard')
async def event_leaderboard(event_id:int,user=Depends(authorized_user)):
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        cur=await con.execute('''SELECT p.user_id,COALESCE(NULLIF(p.display_name,''),'Игрок'),
            COUNT(g.id) AS points FROM app_event_participants ep
            JOIN app_user_profiles p ON p.user_id=ep.user_id
            LEFT JOIN game_actions g ON g.user_id=ep.user_id AND g.created_at>=datetime((SELECT starts_at FROM app_events WHERE id=?),'unixepoch')
            WHERE ep.event_id=? GROUP BY p.user_id ORDER BY points DESC LIMIT 20''',(event_id,event_id))
        rows=await cur.fetchall()
    return {'leaderboard':[{'user_id':r[0],'name':r[1],'points':r[2]} for r in rows]}


@app.post('/api/admin/events')
async def admin_create_event(payload:dict,user=Depends(authorized_user)):
    uid=int(user['id'])
    if uid not in {1001346082,5281303052}: raise HTTPException(403,'Нет доступа')
    title=str(payload.get('title','')).strip()[:100]; desc=str(payload.get('description','')).strip()[:500]
    try:
        duration=int(payload.get('duration_hours',24) or 24)
        reward=max(0,min(10000000,int(payload.get('reward_cents',0) or 0)))
    except (TypeError,ValueError,OverflowError):
        raise HTTPException(400,'Проверь длительность и размер награды')
    if not title or duration<1 or duration>720: raise HTTPException(400,'Укажи название и длительность от 1 до 720 часов')
    now=time.time()
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        cur=await con.execute('INSERT INTO app_events(title,description,starts_at,ends_at,reward_cents,max_winners,active,created_at) VALUES(?,?,?,?,?,3,1,?)',
            (title,desc,now,now+duration*3600,reward,now)); eid=cur.lastrowid; await con.commit()
    return {'ok':True,'event_id':eid}


# =========================================================
# INVENTORY GIFTS + PLAYER MARKET
# =========================================================

@app.get('/api/gifts')
async def inventory_gifts(user=Depends(authorized_user)):
    uid=int(user['id'])
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        cur=await con.execute('''SELECT g.id,g.item_id,g.sender_id,g.recipient_id,g.item_name,g.value_cents,g.created_at,
            COALESCE(s.display_name,'Игрок'),COALESCE(r.display_name,'Игрок')
            FROM inventory_gifts g LEFT JOIN app_user_profiles s ON s.user_id=g.sender_id
            LEFT JOIN app_user_profiles r ON r.user_id=g.recipient_id
            WHERE g.sender_id=? OR g.recipient_id=? ORDER BY g.id DESC LIMIT 50''',(uid,uid))
        rows=await cur.fetchall()
    return {'gifts':[{'id':r[0],'item_id':r[1],'sender_id':r[2],'recipient_id':r[3],
        'item_name':r[4],'value_cents':r[5],'created_at':r[6],'sender_name':r[7],
        'recipient_name':r[8],'direction':'sent' if int(r[2])==uid else 'received'} for r in rows]}


@app.post('/api/inventory/{item_id}/gift')
async def gift_inventory_item(item_id:int,payload:dict,user=Depends(authorized_user)):
    uid=int(user['id']); username=str(payload.get('username','')).strip().lstrip('@')[:64]
    if not username: raise HTTPException(400,'Введи Telegram username получателя')
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        await con.execute('BEGIN IMMEDIATE')
        cur=await con.execute('SELECT user_id FROM app_user_profiles WHERE LOWER(username)=LOWER(?) LIMIT 1',(username,))
        target=await cur.fetchone()
        if not target: await con.rollback(); raise HTTPException(404,'Пользователь не найден. Он должен хотя бы один раз открыть JAKONI UP.')
        recipient=int(target[0])
        if recipient==uid: await con.rollback(); raise HTTPException(400,'Нельзя отправить подарок самому себе')
        cur=await con.execute("SELECT item_name,value_cents FROM user_inventory WHERE id=? AND user_id=? AND status='available'",(item_id,uid))
        item=await cur.fetchone()
        if not item: await con.rollback(); raise HTTPException(404,'Предмет недоступен для передачи')
        cur=await con.execute("UPDATE user_inventory SET user_id=?,source=? WHERE id=? AND user_id=? AND status='available'",(recipient,f'gift_from:{uid}',item_id,uid))
        if not cur.rowcount: await con.rollback(); raise HTTPException(409,'Предмет уже передан или недоступен')
        await con.execute('INSERT INTO inventory_gifts(item_id,sender_id,recipient_id,item_name,value_cents,created_at) VALUES(?,?,?,?,?,?)',(item_id,uid,recipient,item[0],int(item[1]),time.time()))
        await con.execute('INSERT INTO game_actions(user_id,game,amount,detail) VALUES(?,?,0,?)',(uid,'gift_sent',json.dumps({'item_id':item_id,'recipient_id':recipient,'item_name':item[0]},ensure_ascii=False)))
        await con.execute('INSERT INTO game_actions(user_id,game,amount,detail) VALUES(?,?,0,?)',(recipient,'gift_received',json.dumps({'item_id':item_id,'sender_id':uid,'item_name':item[0]},ensure_ascii=False)))
        await con.commit()
    return {'ok':True,'recipient_id':recipient,'item_name':item[0]}


@app.get('/api/skin-catalog')
async def get_skin_catalog(q: str = '', min_price: int = 0, max_price: int = 1000000,
                           offset: int = 0, user=Depends(authorized_user)):
    """Read-only catalogue of the fixed LIS-SKINS price snapshot."""
    term = f"%{str(q).strip()[:80]}%"
    low = max(0, min(int(min_price or 0), 100000000))
    high = max(low, min(int(max_price or 1000000), 100000000))
    start = max(0, min(int(offset or 0), 1000000))
    limit = 40
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        cur = await con.execute('''
            SELECT market_hash_name, display_name, image_url, price_cents, price_text, fetched_at
            FROM upgrade_catalog
            WHERE market_hash_name NOT LIKE 'DOTA2::%'
              AND price_cents BETWEEN ? AND ?
              AND (market_hash_name LIKE ? OR display_name LIKE ?)
            ORDER BY display_name COLLATE NOCASE ASC
            LIMIT ? OFFSET ?
        ''', (low, high, term, term, limit, start))
        rows = await cur.fetchall()
        cur = await con.execute('''
            SELECT COUNT(*) FROM upgrade_catalog
            WHERE market_hash_name NOT LIKE 'DOTA2::%'
              AND price_cents BETWEEN ? AND ?
              AND (market_hash_name LIKE ? OR display_name LIKE ?)
        ''', (low, high, term, term))
        total = int((await cur.fetchone())[0] or 0)
    return {
        'items': [{
            'name': r[0], 'display_name': r[1], 'image': r[2],
            'price_cents': int(r[3]), 'price_text': r[4], 'updated_at': float(r[5] or 0)
        } for r in rows],
        'total': total, 'offset': start, 'limit': limit,
        'has_more': start + len(rows) < total,
        'price_source': 'lis_skins_fixed',
        'purchasable_here': False
    }


@app.get('/api/market')
async def get_skin_market(q:str='',user=Depends(authorized_user)):
    uid=int(user['id']); term=f"%{str(q).strip()[:80]}%"
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        cur=await con.execute('''SELECT l.id,l.item_id,l.seller_id,l.price_cents,i.item_name,i.item_image,i.value_cents,
            COALESCE(p.display_name,'Игрок'),l.created_at FROM skin_market_listings l
            JOIN user_inventory i ON i.id=l.item_id LEFT JOIN app_user_profiles p ON p.user_id=l.seller_id
            WHERE l.status='active' AND i.status='market_listed' AND i.item_name LIKE ? ORDER BY l.id DESC LIMIT 100''',(term,))
        rows=await cur.fetchall()
    return {'listings':[{'id':r[0],'item_id':r[1],'seller_id':r[2],'price_cents':r[3],'name':r[4],
        'image':r[5],'value_cents':r[6],'seller_name':r[7],'created_at':r[8],'own':int(r[2])==uid} for r in rows]}


@app.post('/api/market/list')
async def create_market_listing(payload:dict,user=Depends(authorized_user)):
    uid=int(user['id']); item_id=int(payload.get('item_id',0)); price=int(payload.get('price_cents',0))
    if price<100 or price>100000000: raise HTTPException(400,'Цена должна быть от 1 до 1 000 000 🌑')
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        await con.execute('BEGIN IMMEDIATE')
        cur=await con.execute("SELECT item_name,value_cents FROM user_inventory WHERE id=? AND user_id=? AND status='available'",(item_id,uid)); item=await cur.fetchone()
        if not item: await con.rollback(); raise HTTPException(404,'Предмет недоступен для продажи')
        base_value=max(0,int(item[1] or 0))
        max_allowed=int(base_value*1.5)
        if base_value<=0 or price>max_allowed:
            await con.rollback()
            raise HTTPException(400, f'Максимальная цена — {max_allowed/100:.2f} 🌑 (150% стоимости предмета)')
        try: await con.execute("INSERT INTO skin_market_listings(item_id,seller_id,price_cents,status,created_at) VALUES(?,?,?,'active',?)",(item_id,uid,price,time.time()))
        except Exception: await con.rollback(); raise HTTPException(409,'Этот предмет уже выставлен на маркет')
        await con.execute("UPDATE user_inventory SET status='market_listed' WHERE id=? AND user_id=?",(item_id,uid))
        await con.commit()
    return {'ok':True,'item_name':item[0],'price_cents':price}


@app.post('/api/market/{listing_id}/buy')
async def buy_market_listing(listing_id:int,user=Depends(authorized_user)):
    uid=int(user['id'])
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        await con.execute('BEGIN IMMEDIATE')
        cur=await con.execute("SELECT item_id,seller_id,price_cents FROM skin_market_listings WHERE id=? AND status='active'",(listing_id,)); listing=await cur.fetchone()
        if not listing: await con.rollback(); raise HTTPException(404,'Лот уже недоступен')
        item_id,seller,price=map(int,listing)
        if seller==uid: await con.rollback(); raise HTTPException(400,'Нельзя купить собственный лот')
        cur=await con.execute('SELECT balance_cents FROM users WHERE user_id=? AND is_active=1',(uid,)); buyer=await cur.fetchone()
        if not buyer or int(buyer[0])<price: await con.rollback(); raise HTTPException(400,'Недостаточно средств')
        cur=await con.execute("SELECT item_name,item_image,value_cents FROM user_inventory WHERE id=? AND user_id=? AND status='market_listed'",(item_id,seller)); item=await cur.fetchone()
        if not item: await con.rollback(); raise HTTPException(409,'Предмет больше не доступен')
        await con.execute('UPDATE users SET balance_cents=balance_cents-? WHERE user_id=?',(price,uid))
        await con.execute('UPDATE users SET balance_cents=balance_cents+? WHERE user_id=?',(price,seller))
        cur=await con.execute("UPDATE skin_market_listings SET status='sold',buyer_id=?,bought_at=? WHERE id=? AND status='active'",(uid,time.time(),listing_id))
        if not cur.rowcount: await con.rollback(); raise HTTPException(409,'Лот уже куплен')
        await con.execute("UPDATE user_inventory SET user_id=?,status='available',source='market_purchase' WHERE id=? AND user_id=?",(uid,item_id,seller))
        await con.execute('INSERT INTO game_actions(user_id,game,amount,detail) VALUES(?,?,?,?)',(uid,'market_buy',-price,json.dumps({'listing_id':listing_id,'item_id':item_id},ensure_ascii=False)))
        await con.execute('INSERT INTO game_actions(user_id,game,amount,detail) VALUES(?,?,?,?)',(seller,'market_sale',price,json.dumps({'listing_id':listing_id,'item_id':item_id},ensure_ascii=False)))
        await con.commit()
    return {'ok':True,'item_name':item[0],'price_cents':price}


@app.post('/api/market/{listing_id}/cancel')
async def cancel_market_listing(listing_id:int,user=Depends(authorized_user)):
    uid=int(user['id'])
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        await con.execute('BEGIN IMMEDIATE')
        cur=await con.execute("SELECT item_id FROM skin_market_listings WHERE id=? AND seller_id=? AND status='active'",(listing_id,uid)); row=await cur.fetchone()
        if not row: await con.rollback(); raise HTTPException(404,'Лот не найден')
        await con.execute("UPDATE skin_market_listings SET status='cancelled' WHERE id=?",(listing_id,))
        await con.execute("UPDATE user_inventory SET status='available' WHERE id=? AND user_id=? AND status='market_listed'",(row[0],uid))
        await con.commit()
    return {'ok':True}


# Official game-data rarity metadata from the ByMykel CSGO-API.
# Cached in process memory; names are normalized only for matching StatTrak/Souvenir/wear variants.
_skin_rarity_cache = {'loaded_at': 0.0, 'items': {}}


def _rarity_lookup_key(value):
    value = str(value or '').strip()
    value = re.sub(r'^★\s*', '', value)
    value = re.sub(r'^(?:StatTrak™\s*|StatTrak\s*|Souvenir\s*)', '', value, flags=re.IGNORECASE)
    value = re.sub(r'\s+\((?:Factory New|Minimal Wear|Field-Tested|Well-Worn|Battle-Scarred)\)$', '', value, flags=re.IGNORECASE)
    return re.sub(r'\s+', ' ', value).casefold()


async def _load_skin_rarity_map(force=False):
    global _skin_rarity_cache
    if _skin_rarity_cache['items'] and not force and time.time() - _skin_rarity_cache['loaded_at'] < 86400:
        return _skin_rarity_cache['items']
    urls = (
        'https://cdn.jsdelivr.net/gh/ByMykel/CSGO-API@main/public/api/en/skins.json',
        'https://raw.githubusercontent.com/ByMykel/CSGO-API/main/public/api/en/skins.json',
    )
    last_error = None
    for url in urls:
        try:
            timeout = aiohttp.ClientTimeout(total=35, connect=10)
            async with aiohttp.ClientSession(timeout=timeout, headers={'User-Agent':'JAKONI-UP/1.0'}) as session:
                async with session.get(url) as resp:
                    if resp.status != 200:
                        raise RuntimeError(f'rarity feed HTTP {resp.status}')
                    rows = await resp.json(content_type=None)
            result = {}
            if isinstance(rows, list):
                for row in rows:
                    if not isinstance(row, dict):
                        continue
                    rarity = row.get('rarity') or {}
                    if isinstance(rarity, str):
                        rarity = {'name': rarity}
                    if not isinstance(rarity, dict):
                        continue
                    weapon = row.get('weapon') or {}
                    pattern = row.get('pattern') or {}
                    candidates = [row.get('name')]
                    if isinstance(weapon, dict) and isinstance(pattern, dict) and weapon.get('name') and pattern.get('name'):
                        candidates.append(f"{weapon['name']} | {pattern['name']}")
                    info = {
                        'name': str(rarity.get('name') or '').strip(),
                        'color': str(rarity.get('color') or '').strip(),
                        'id': str(rarity.get('id') or '').strip(),
                    }
                    if not info['name']:
                        continue
                    for candidate in candidates:
                        key = _rarity_lookup_key(candidate)
                        if key:
                            result[key] = info
            if not result:
                raise RuntimeError('rarity feed contains no usable metadata')
            _skin_rarity_cache = {'loaded_at': time.time(), 'items': result}
            print(f"[JAKONI_RARITY] loaded {len(result)} authoritative skin rarity records")
            return result
        except Exception as exc:
            last_error = exc
            print(f'[JAKONI_RARITY] source failed: {type(exc).__name__}: {exc}')
    if _skin_rarity_cache['items']:
        return _skin_rarity_cache['items']
    raise HTTPException(503, 'Метаданные редкости временно недоступны')


@app.get('/api/skin-rarity')
async def skin_rarity_catalog(user=Depends(authorized_user)):
    items = await _load_skin_rarity_map()
    return {'items': items, 'source': 'ByMykel CSGO-API game data'}


@app.get('/api/skin-image')
@app.get('/api/skin-image/')
async def skin_image_proxy(name: str):
    """Single image route: exact market name -> catalog -> persistent local cache."""
    requested_name = re.sub(r'\s+', ' ', str(name or '').strip())
    requested_name = re.sub(r'^Sticket\s*\|', 'Sticker |', requested_name, flags=re.I)
    requested_name = re.sub(r'^M4A1-S\s*\|\s*Wash Me Please(?=\s*(?:\(|$))', 'M4A1-S | Wash me plz', requested_name, flags=re.IGNORECASE)
    if not requested_name:
        raise HTTPException(400, 'Не указано название предмета')

    # Resolve display names only through exact canonical rows. Do not scan by base name:
    # that could mix wear, StatTrak and Souvenir variants.
    canonical_name = requested_name
    try:
        async with aiosqlite.connect(DB_PATH, timeout=15) as con:
            cur = await con.execute("SELECT market_hash_name FROM upgrade_catalog WHERE market_hash_name=? OR display_name=? ORDER BY CASE WHEN market_hash_name=? THEN 0 ELSE 1 END LIMIT 1", (requested_name, requested_name, requested_name))
            row = await cur.fetchone()
            if row and row[0]:
                canonical_name = str(row[0]).strip()
    except Exception as exc:
        print(f'[JAKONI_IMAGE_NAME_RESOLVE] name={requested_name[:100]} error={type(exc).__name__}')

    image = await get_catalog_image(canonical_name)
    # Cases may contain a display-name variant while the same exact skin has
    # already been cached by inventory/upgrades. Reuse that persisted image
    # before returning 404; never select a different wear/StatTrak variant.
    if not image:
        try:
            async with aiosqlite.connect(DB_PATH, timeout=15) as con:
                probes = [
                    ("SELECT item_image FROM user_inventory WHERE item_name=? AND TRIM(item_image)<>'' ORDER BY id DESC LIMIT 1", (canonical_name,)),
                    ("SELECT prize_image_url FROM giveaways WHERE prize_name=? AND TRIM(prize_image_url)<>'' ORDER BY id DESC LIMIT 1", (canonical_name,)),
                    ("SELECT output_image FROM contract_history WHERE output_name=? AND TRIM(output_image)<>'' ORDER BY id DESC LIMIT 1", (canonical_name,)),
                ]
                for sql, params in probes:
                    try:
                        cur = await con.execute(sql, params)
                        found = await cur.fetchone()
                        candidate = str(found[0] or '').strip() if found else ''
                        if candidate.startswith(('https://','http://')):
                            image = await cache_skin_image(candidate, canonical_name)
                        elif candidate.startswith('/static/'):
                            local = (WEB_DIR / candidate.removeprefix('/static/')).resolve()
                            if local.is_relative_to(WEB_DIR.resolve()) and local.is_file() and local.stat().st_size > 256:
                                image = candidate
                        if image:
                            break
                    except Exception:
                        continue
        except Exception as exc:
            print(f'[JAKONI_IMAGE_EXISTING_CACHE] name={canonical_name[:80]} error={type(exc).__name__}')
    if not image:
        raise HTTPException(404, 'Изображение не найдено')
    if image.startswith('/static/'):
        return RedirectResponse(url=image, status_code=307)
    if image.startswith(('https://', 'http://')):
        return RedirectResponse(url=image, status_code=307)
    raise HTTPException(404, 'Изображение не найдено')


@app.get('/api/cases')
async def cases(user=Depends(authorized_user)):
    await load_custom_cases()
    if _upgrade_population_task is not None and not _upgrade_population_task.done():
        # The catalogue is populated in the background. The case page has
        # built-in fallback pools and should render immediately on cold start.
        try:
            await asyncio.wait_for(asyncio.shield(_upgrade_population_task), timeout=0.25)
        except (asyncio.TimeoutError, Exception):
            pass
    # Do not hide the storefront while the LIS-SKINS/upgrade catalogue is warming up.
    # The configured paid cases remain available as a fallback until the real-price
    # catalogue has enough records to rebuild their drop pools.
    await ensure_paid_case_catalog()
    free_catalog_ready = True
    try:
        await ensure_free_case_catalog()
    except HTTPException as exc:
        free_catalog_ready = False
        print(f'[JAKONI] Free case catalogue is not ready yet: {exc.detail}')
        # Keep free-case values inside the requested 10–18 crystal range even when the
        # external catalogue is temporarily unavailable.
        for free_case in (PROMO_FREE_CASE, DAILY_FREE_CASE):
            safe_items = []
            for item in free_case.get('items', []):
                name, category = item[0], item[1]
                low = max(1000, min(1800, int(item[2])))
                high = max(1000, min(1800, int(item[3])))
                safe_items.append((name, category, low, max(low, high)))
            free_case['items'] = safe_items
    # The storefront uses real CS case artwork from Steam's public market pages.
    # Cache the resolved CDN URLs so opening the home page does not hit Steam on every refresh.
    async def resolve_case_image(case):
        local_image = case.get('case_image_url', '')
        if local_image:
            return local_image
        key = case.get('case_market_name', '')
        if not key:
            return ''
        if key in _case_images:
            return _case_images[key]
        try:
            timeout = aiohttp.ClientTimeout(total=10)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                image = await fetch_steam_case_image(session, key)
            if image:
                image = await cache_skin_image(image, key)
                _case_images[key] = image
            return image
        except Exception:
            return ''

    # Always render both free cases. Their item pool has an independent
    # fallback and must not disappear when the upgrade catalogue is filtered.
    storefront_cases = [PROMO_FREE_CASE, DAILY_FREE_CASE] + CASES
    images = await asyncio.gather(*(resolve_case_image(c) for c in storefront_cases))
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        cur = await con.execute('SELECT claimed_at FROM daily_case_claims WHERE user_id=?', (int(user['id']),))
        claim = await cur.fetchone()
    remaining = max(0, int(86400 - (time.time() - float(claim[0])))) if claim else 0
    return {
        'daily_free_status': {'can_open': remaining <= 0, 'remaining_seconds': remaining, 'next_available_at': (float(claim[0])+86400) if claim else None},
        'cases': [
            {
                'id': c['id'],
                'name': c['name'],
                'emoji': c['emoji'],
                'case_image_url': images[i] or '',
                'price_cents': c['price'],
                'color': c['color'],
                'is_hit': bool(c.get('is_hit', False)),
                'border_style': c.get('border_style', 'purple'),
                'display_order': int(c.get('display_order', 999) or 999),
                'items_count': len(c['items']),
                'promo_only': c['id'] == PROMO_FREE_CASE['id'],
                'daily_free': c['id'] == DAILY_FREE_CASE['id']
            }
            for i, c in enumerate(storefront_cases)
        ]
    }


@app.get('/api/cases/{case_id}')
async def case_detail(
    case_id: str,
    user=Depends(authorized_user)
):
    await load_custom_cases()
    await ensure_paid_case_catalog()
    case = next(
        (c for c in (CASES + [PROMO_FREE_CASE, DAILY_FREE_CASE]) if c['id'] == case_id),
        None
    )

    if not case:
        raise HTTPException(
            404,
            'Кейс не найден'
        )
    if case.get('price', 0) == 0 and case.get('id') in ('promo_free', 'daily_free'):
        try:
            await ensure_free_case_catalog()
        except HTTPException:
            pass

    # Case contents are already frozen in the local LIS-SKINS snapshot. Do not
    # call Steam/Market.CSGO here: the case page must render even when an
    # external market is slow or unavailable.
    records = []
    for item in case['items']:
        name = str(item[0])
        kind = str(item[1] or '')
        exact_hash = market_hash_name(name, kind)
        display_name = name
        if case['id'] in ('promo_free', 'daily_free'):
            cached_meta = _FREE_CASE_META.get(name) or {}
            display_name = str(cached_meta.get('display_name') or re.sub(
                r'\s+\((?:Factory New|Minimal Wear|Field-Tested|Well-Worn|Battle-Scarred)\)$',
                '', name, flags=re.IGNORECASE))
        records.append({
            'name': name,
            'market_hash_name': exact_hash,
            'display_name': display_name,
            # All case items use the same exact-name resolver as upgrades/inventory.
            'image_url': '/api/skin-image?name=' + quote(exact_hash, safe=''),
            'price_cents': fallback_value(item),
            'price_text': 'LIS-SKINS fixed RUB v6',
            'price_source': 'lis_skins_fixed_rub'
        })

    chances = case_item_chances(case)
    for i, record in enumerate(records):
        raw_price = int(case['items'][i][2])
        record['price_cents'] = raw_price
        record['chance_percent'] = round(chances[i], 3)
    prices = [int(x[2]) for x in case['items']] + [int(x[3]) for x in case['items']]

    return {
        'case': {
            'id': case['id'],
            'name': case['name'],
            'emoji': case['emoji'],
            'image_url': case.get('case_image_url') or await get_case_image(case['name']),
            'price_cents': case['price'],
            'color': case['color'],
            'min_cents': (
                min(prices)
                if prices else case['lo']
            ),
            'max_cents': (
                max(prices)
                if prices else case['hi']
            )
        },
        'items': records
    }


@app.post('/api/cases/open')
async def open_case(
    payload: dict,
    user=Depends(authorized_user)
):
    """Open 1/3/5 paid cases in one atomic server transaction."""
    await load_custom_cases()
    await ensure_paid_case_catalog()
    uid = int(user['id'])
    cid = str(payload.get('case_id', '')).strip()
    count = int(payload.get('count', 1) or 1)
    if cid == DAILY_FREE_CASE['id']:
        await ensure_free_case_catalog()

    if count not in (1, 3, 5):
        raise HTTPException(400, 'Можно открыть только 1, 3 или 5 кейсов')

    case = next((c for c in CASES if c['id'] == cid), None)
    is_daily_free = cid == DAILY_FREE_CASE['id']
    if is_daily_free:
        case = DAILY_FREE_CASE
    if not case:
        if cid == PROMO_FREE_CASE['id']:
            raise HTTPException(400, 'Промо-кейс открывается только через промокод')
        raise HTTPException(404, 'Кейс не найден')
    if is_daily_free and count != 1:
        raise HTTPException(400, 'Бесплатный кейс можно открыть один раз')

    if is_daily_free:
        async with aiosqlite.connect(DB_PATH, timeout=30) as con:
            await con.execute('BEGIN IMMEDIATE')
            cur = await con.execute('SELECT claimed_at FROM daily_case_claims WHERE user_id=?', (uid,))
            claim = await cur.fetchone()
            now = time.time()
            if claim and now - float(claim[0]) < 86400:
                await con.rollback()
                left = int(86400 - (now - float(claim[0])))
                raise HTTPException(429, f'Бесплатный кейс уже открыт. Попробуй через {left // 3600} ч.')
            # Claim is written together with the awarded inventory item below.
            await con.rollback()
    # Для каждого пользователя AK-47 | Slate выпадает по персональному
    # циклу: случайно через 27–34 открытия фарм-кейса. Прогресс хранится в БД.
    farm_progress = 0
    farm_target = 0
    if cid == 'farm':
        async with aiosqlite.connect(DB_PATH, timeout=30) as con:
            await con.execute("""CREATE TABLE IF NOT EXISTS farm_slate_pity (
                user_id INTEGER PRIMARY KEY, opens_since INTEGER NOT NULL DEFAULT 0,
                target_opens INTEGER NOT NULL DEFAULT 27)""")
            await con.execute('INSERT OR IGNORE INTO farm_slate_pity(user_id,opens_since,target_opens) VALUES(?,0,?)', (uid, random.randint(27,34)))
            cur = await con.execute('SELECT opens_since,target_opens FROM farm_slate_pity WHERE user_id=?', (uid,))
            farm_progress, farm_target = await cur.fetchone()
    drops = []
    farm_slate_name = 'AK-47 | Slate'
    for _ in range(count):
        if cid == 'farm':
            farm_progress += 1
            force_slate = farm_progress >= farm_target
            drop = pick_item(case, exclude_names=[] if force_slate else [farm_slate_name], force_name=farm_slate_name if force_slate else None)
            if force_slate:
                farm_progress = 0
                farm_target = random.randint(27,34)
        else:
            drop = pick_item(case)
        hash_name = market_hash_name(drop['name'], drop['kind'])
        value = int(drop['value'])
        price_source = 'lis_skins_case_snapshot'
        price_text = 'Фиксированная награда кейса'
        image = await get_catalog_image(hash_name)
        if not image:
            image = '/api/skin-image?name=' + quote(hash_name, safe='')
        drops.append({
            'name': drop['name'], 'kind': drop['kind'], 'market_hash_name': hash_name,
            'value_cents': value, 'image_url': image,
            'price_source': price_source, 'price_text': price_text
        })

    total_price = 0 if is_daily_free else int(case['price']) * count
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        await con.execute('BEGIN IMMEDIATE')
        if is_daily_free:
            cur = await con.execute('SELECT claimed_at FROM daily_case_claims WHERE user_id=?', (uid,))
            existing_claim = await cur.fetchone()
            now_claim = time.time()
            if existing_claim and now_claim - float(existing_claim[0]) < 86400:
                await con.rollback()
                left = int(86400 - (now_claim - float(existing_claim[0])))
                raise HTTPException(429, f'Бесплатный кейс уже открыт. Попробуй через {left // 3600} ч.')
        cur = await con.execute('SELECT balance_cents FROM users WHERE user_id=? AND is_active=1', (uid,))
        row = await cur.fetchone()
        if not row:
            await con.rollback(); raise HTTPException(403, 'Аккаунт не активен или не найден')
        if row[0] < total_price:
            await con.rollback(); raise HTTPException(400, f'Недостаточно JAKONI Moon. Нужно {total_price/100:.2f} 🌑')
        await con.execute('UPDATE users SET balance_cents=balance_cents-? WHERE user_id=?', (total_price, uid))
        await con.execute('INSERT INTO ledger(user_id,amount_cents,reason) VALUES(?,?,?)', (uid, -total_price, f"Открытие {count}× кейса {case['name']}"))
        if total_price > 0:
            await con.execute(
                'INSERT INTO economy_events(user_id,event_type,amount_cents,details_json,created_at) VALUES(?,?,?,?,?)',
                (uid, 'paid_case_spend', total_price, json.dumps({'case_id': cid, 'count': count}, ensure_ascii=False), time.time())
            )
        if is_daily_free:
            await con.execute('INSERT INTO daily_case_claims(user_id,claimed_at) VALUES(?,?) ON CONFLICT(user_id) DO UPDATE SET claimed_at=excluded.claimed_at', (uid, time.time()))
        if cid == 'farm':
            await con.execute('UPDATE farm_slate_pity SET opens_since=?, target_opens=? WHERE user_id=?', (farm_progress, farm_target, uid))
        item_ids = []
        for drop in drops:
            cur = await con.execute("""INSERT INTO user_inventory
                (user_id,item_name,item_image,value_cents,status,source)
                VALUES(?,?,?,?,?,?)""", (uid, drop['market_hash_name'], drop['image_url'], drop['value_cents'], 'available', f"case:{case['id']}:{drop['price_source']}"))
            item_ids.append(cur.lastrowid)
            await con.execute("""INSERT INTO drop_feed
                (user_id,display_name,item_name,item_value,item_image)
                VALUES(?,?,?,?,?)""", (uid, user.get('first_name', 'Игрок'), drop['name'], drop['value_cents'], drop['image_url']))
            await con.execute("""INSERT INTO game_actions(user_id,game,amount,detail)
                VALUES(?,?,?,?)""", (uid, 'case', -case['price'], json.dumps({'case': cid, 'item': drop['name'], 'value': drop['value_cents'], 'price_source': drop['price_source']}, ensure_ascii=False)))
        await con.commit()

    result_items = [{
        'id': item_ids[i], 'name': d['name'],
        'display_name': (re.sub(r'\s+\((?:Factory New|Minimal Wear|Field-Tested|Well-Worn|Battle-Scarred)\)$', '', d['name'], flags=re.IGNORECASE)
                         if is_daily_free else d['name']),
        'kind': d['kind'],
        'market_hash_name': d['market_hash_name'], 'value_cents': d['value_cents'],
        'image_url': d['image_url'], 'price_source': d['price_source'], 'price_text': d['price_text']
    } for i, d in enumerate(drops)]
    return {'ok': True, 'count': count, 'total_price_cents': total_price,
            'items': result_items, 'item': result_items[0],
            'balance_cents': max(0, int(row[0]) - total_price)}

# =========================================================
# INVENTORY
# =========================================================

@app.get('/api/inventory')
async def inventory(user=Depends(authorized_user)):
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        # Refresh outstanding withdrawals whenever the inventory is opened.
        # This prevents items from remaining in "Покупка / отправка" merely
        # because the user did not open the separate status poll.
        await ensure_market_withdrawals_schema(con)
        cur_pending = await con.execute(
            "SELECT custom_id,item_id,user_id,hash_name,status,api_key_slot FROM market_withdrawals "
            "WHERE user_id=? AND status IN ('processing','pending') AND updated_at<=? "
            "ORDER BY updated_at ASC LIMIT 5",
            (int(user['id']), time.time() - 10)
        )
        for pending_row in await cur_pending.fetchall():
            await refresh_market_withdrawal(con, pending_row)
        # После подтверждения Market.CSGO предмет сразу исчезает из инвентаря.
        await con.execute(
            '''
            UPDATE user_inventory
            SET status='withdrawn'
            WHERE user_id=?
              AND status IN ('trade_accepted','withdraw_processing')
              AND id IN (
                  SELECT item_id FROM market_withdrawals
                  WHERE user_id=? AND status='accepted'
              )
            ''',
            (int(user['id']), int(user['id']))
        )
        await con.commit()

        cur = await con.execute(
            '''
            SELECT
                id,
                item_name,
                item_image,
                value_cents,
                status,
                created_at
            FROM user_inventory
            WHERE user_id=? AND status IN ('available','withdraw_requested','withdraw_processing','withdraw_review','trade_accepted')
            ORDER BY value_cents DESC, id DESC
            LIMIT 100
            ''',
            (int(user['id']),)
        )

        rows = await cur.fetchall()

    # Подставляем изображения старым предметам,
    # у которых ранее image_url был пустым.
    items = []

    for i, n, img, v, s, d in rows:

        if not img or not str(img).startswith('/static/skins/'):
            img = await get_catalog_image(n) or await cache_skin_image(img, n)

            if img:
                async with aiosqlite.connect(DB_PATH, timeout=30) as con:
                    await con.execute(
                        '''
                        UPDATE user_inventory
                        SET item_image=?
                        WHERE id=?
                        ''',
                        (img, i)
                    )
                    await con.commit()

        items.append({
            'id': i,
            'name': n,
            'image': img,
            'value_cents': v,
            'status': s,
            'created_at': d
        })

    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        cur = await con.execute("SELECT COUNT(*) FROM game_actions WHERE user_id=? AND game='case'", (int(user['id']),))
        opened_cases = int((await cur.fetchone())[0] or 0)
        cur = await con.execute("SELECT COUNT(*) FROM game_actions WHERE user_id=? AND game='upgrade'", (int(user['id']),))
        upgrades = int((await cur.fetchone())[0] or 0)
        try:
            cur = await con.execute("SELECT COUNT(*) FROM app_star_promo_redemptions WHERE user_id=?", (int(user['id']),))
            star_promos = int((await cur.fetchone())[0] or 0)
        except Exception:
            star_promos = 0
        try:
            cur = await con.execute("SELECT COUNT(*) FROM app_case_promo_redemptions WHERE user_id=?", (int(user['id']),))
            case_promos = int((await cur.fetchone())[0] or 0)
        except Exception:
            case_promos = 0
    return {'items': items, 'stats': {'opened_cases': opened_cases, 'upgrades': upgrades, 'activated_promocodes': star_promos + case_promos}}


@app.get('/api/referrals')
async def referral_list(page: int = 1, user=Depends(authorized_user)):
    uid = int(user['id'])
    page = max(1, int(page or 1))
    page_size = 10
    now = time.time()
    cutoff = now - 3 * 86400
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        await touch_app_user_profile(con, user)
        await con.commit()
        cur = await con.execute('SELECT COUNT(*) FROM users WHERE referrer_id=?', (uid,))
        total = int((await cur.fetchone())[0] or 0)
        cur = await con.execute('SELECT COUNT(*) FROM users u JOIN app_user_profiles p ON p.user_id=u.user_id WHERE u.referrer_id=? AND p.last_seen_at>=?', (uid, cutoff))
        active_total = int((await cur.fetchone())[0] or 0)
        pages = max(1, (total + page_size - 1) // page_size)
        page = min(page, pages)
        cur = await con.execute('''
            SELECT u.user_id, u.created_at,
                   COALESCE(p.display_name,''), COALESCE(p.username,''), COALESCE(p.photo_url,''),
                   p.first_seen_at, p.last_seen_at
            FROM users u
            LEFT JOIN app_user_profiles p ON p.user_id=u.user_id
            WHERE u.referrer_id=?
            ORDER BY u.created_at DESC, u.user_id DESC
            LIMIT ? OFFSET ?
        ''', (uid, page_size, (page - 1) * page_size))
        rows = await cur.fetchall()
    referrals = []
    for rid, invited_at, display_name, username, photo_url, first_seen, last_seen in rows:
        # Telegram display name may contain multiple words; show only its first word.
        label_source = (display_name or username or 'Игрок').strip()
        first_word = label_source.split()[0] if label_source else 'Игрок'
        is_active = bool(last_seen and float(last_seen) >= cutoff)
        referrals.append({
            'user_id': rid,
            'name': first_word,
            'username': username,
            'avatar': photo_url,
            'invited_at': invited_at or '',
            'activated_at': (time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(first_seen)) if first_seen else ''),
            'last_active_at': (time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(last_seen)) if last_seen else ''),
            'active': is_active
        })
    return {'items': referrals, 'page': page, 'pages': pages, 'total': total, 'active_total': active_total, 'page_size': page_size}


@app.get('/api/referrals/earnings')
async def referral_earnings(user=Depends(authorized_user)):
    uid=int(user['id'])
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        await ensure_feature_schema(con)
        cur=await con.execute('SELECT balance_cents,earned_cents,withdrawn_cents FROM app_referral_wallets WHERE user_id=?',(uid,))
        wallet=await cur.fetchone() or (0,0,0)
        cur=await con.execute('SELECT COUNT(*),COALESCE(SUM(deposit_cents),0) FROM app_referral_deposit_rewards WHERE referrer_id=?',(uid,))
        stats=await cur.fetchone()
        cur=await con.execute("SELECT t.kind,t.amount_cents,t.created_at,t.referred_user_id,COALESCE(p.display_name,'Игрок') FROM app_referral_wallet_transactions t LEFT JOIN app_user_profiles p ON p.user_id=t.referred_user_id WHERE t.user_id=? ORDER BY t.id DESC LIMIT 20",(uid,))
        rows=await cur.fetchall()
    return {'balance_cents':int(wallet[0]),'earned_cents':int(wallet[1]),'withdrawn_cents':int(wallet[2]),
        'deposit_count':int(stats[0] or 0),'referred_deposits_cents':int(stats[1] or 0),
        'minimum_withdraw_cents':10000,'transactions':[{'kind':r[0],'amount_cents':int(r[1]),'created_at':float(r[2]),'referred_user_id':int(r[3]),'name':str(r[4] or 'Игрок').split()[0]} for r in rows]}

@app.post('/api/referrals/withdraw')
async def withdraw_referral_earnings(user=Depends(authorized_user)):
    uid=int(user['id']); now=time.time()
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        await ensure_feature_schema(con); await con.commit(); await con.execute('BEGIN IMMEDIATE')
        cur=await con.execute('SELECT balance_cents FROM app_referral_wallets WHERE user_id=?',(uid,))
        row=await cur.fetchone(); amount=int(row[0] or 0) if row else 0
        if amount<10000:
            await con.rollback(); raise HTTPException(400,'Минимальный вывод — 100 кристаллов')
        cur=await con.execute('UPDATE app_referral_wallets SET balance_cents=0,withdrawn_cents=withdrawn_cents+?,updated_at=? WHERE user_id=? AND balance_cents>=10000',(amount,now,uid))
        if cur.rowcount!=1:
            await con.rollback(); raise HTTPException(409,'Не удалось выполнить вывод. Обнови баланс и попробуй снова.')
        cur=await con.execute('UPDATE users SET balance_cents=balance_cents+? WHERE user_id=? AND is_active=1',(amount,uid))
        if cur.rowcount!=1:
            await con.rollback(); raise HTTPException(404,'Пользователь не найден или заблокирован')
        await con.execute('INSERT INTO app_referral_wallet_transactions(user_id,kind,amount_cents,created_at) VALUES(?,?,?,?)',(uid,'withdrawal',amount,now))
        await con.execute('INSERT INTO ledger(user_id,amount_cents,reason) VALUES(?,?,?)',(uid,amount,'Вывод реферального баланса на основной баланс'))
        await con.commit()
    return {'ok':True,'withdrawn_cents':amount,'message':f'На основной баланс переведено {amount/100:.2f} кристаллов'}

@app.get('/api/inventory/exchange-targets')
async def inventory_exchange_targets(item_id: int, page: int = 1, user=Depends(authorized_user)):
    uid = int(user['id'])
    page = max(1, int(page or 1))
    page_size = 10
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        cur = await con.execute("SELECT value_cents FROM user_inventory WHERE id=? AND user_id=? AND status='available'", (item_id, uid))
        source = await cur.fetchone()
        if not source:
            raise HTTPException(404, 'Предмет не найден или уже недоступен')
        max_value = int(source[0] or 0)
        cur = await con.execute('SELECT COUNT(*) FROM upgrade_catalog WHERE price_cents<=?', (max_value,))
        total = int((await cur.fetchone())[0] or 0)
        pages = max(1, (total + page_size - 1) // page_size)
        page = min(page, pages)
        cur = await con.execute('''
            SELECT market_hash_name,display_name,price_cents,image_url
            FROM upgrade_catalog WHERE price_cents<=?
            ORDER BY price_cents DESC, display_name COLLATE NOCASE ASC
            LIMIT ? OFFSET ?
        ''', (max_value, page_size, (page - 1) * page_size))
        rows = await cur.fetchall()
    image_map = await load_image_catalog()
    items = []
    for name, display, price, image in rows:
        resolved_image = (image or '').strip() or image_map.get(normalize_item_name(name), '') or image_map.get(normalize_item_name(display or name), '')
        items.append({'name': name, 'display_name': display, 'value_cents': int(price), 'image_url': resolved_image})
    return {'items': items, 'page': page, 'pages': pages, 'total': total, 'page_size': page_size, 'max_value_cents': max_value}


@app.post('/api/inventory/exchange')
async def exchange_inventory_item(payload: dict, user=Depends(authorized_user)):
    uid = int(user['id'])
    item_id = int(payload.get('item_id', 0) or 0)
    target_name = str(payload.get('target_name', '')).strip()
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        await con.execute('BEGIN IMMEDIATE')
        cur = await con.execute("SELECT item_name,value_cents FROM user_inventory WHERE id=? AND user_id=? AND status='available'", (item_id, uid))
        source = await cur.fetchone()
        cur = await con.execute('SELECT display_name,price_cents,image_url FROM upgrade_catalog WHERE market_hash_name=?', (target_name,))
        target = await cur.fetchone()
        if not source or not target:
            await con.rollback()
            raise HTTPException(404, 'Предмет или предмет для обмена не найден')
        old_value = int(source[1]); new_value = int(target[1])
        if new_value > old_value:
            await con.rollback()
            raise HTTPException(400, 'Для обмена можно выбрать предмет такой же стоимости или дешевле')
        refund = old_value - new_value
        await con.execute("UPDATE user_inventory SET status='exchanged' WHERE id=? AND user_id=?", (item_id, uid))
        await con.execute("INSERT INTO user_inventory(user_id,item_name,item_image,value_cents,status,source) VALUES(?,?,?,?,?,?)", (uid, target[0], target[2] or '', new_value, 'available', 'inventory_exchange'))
        if refund:
            await con.execute('UPDATE users SET balance_cents=balance_cents+? WHERE user_id=?', (refund, uid))
            await con.execute('INSERT INTO ledger(user_id,amount_cents,reason) VALUES(?,?,?)', (uid, refund, 'Возврат разницы при обмене скина'))
        await con.commit()
    return {'ok': True, 'refund_cents': refund, 'message': f'Обмен выполнен. Возвращено {refund/100:.2f} 🌑'}


# =========================================================
# LIVE FEED
# =========================================================

@app.get('/api/live')
async def live(user=Depends(authorized_user)):
    now = time.time()

    async with aiosqlite.connect(DB_PATH, timeout=30) as con:

        cur = await con.execute(
            '''
            SELECT COUNT(*)
            FROM app_presence
            WHERE last_seen>=?
            ''',
            (now - 90,)
        )

        online = (await cur.fetchone())[0]

        cur = await con.execute(
            '''
            SELECT
                display_name,
                item_name,
                item_value,
                created_at,
                item_image
            FROM drop_feed
            ORDER BY id DESC
            LIMIT 30
            '''
        )

        rows = await cur.fetchall()

    drops = []

    for n, i, v, d, img in rows:

        # Use the canonical item name; stale /static URLs are not exposed to WebView.
        img = '/api/skin-image?name=' + quote(str(i or ''), safe='') if i else (img or '')
        drops.append({'name': n, 'item': i, 'value': v, 'created_at': d, 'image': img})

    return {
        'online': online,
        'drops': drops
    }


@app.post('/api/presence')
async def presence(user=Depends(authorized_user)):
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        await touch_app_user_profile(con, user)

        await con.execute(
            '''
            INSERT INTO app_presence(
                user_id,
                last_seen
            )
            VALUES(?,?)

            ON CONFLICT(user_id)
            DO UPDATE SET
                last_seen=excluded.last_seen
            ''',
            (
                int(user['id']),
                time.time()
            )
        )

        await con.commit()

    return {
        'ok': True
    }


# =========================================================
# UPGRADE CATALOG: 1000 REAL CS2 SKINS
# Upgrade targets remain 25..20000 🌑; case-only real skins from 10..24.99 🌑 are stored alongside them.
# price_cents stores hundredths: 10.00 -> 1000, 25.00 -> 2500, 20000.00 -> 2000000.
# =========================================================
async def _fetch_usd_rub_rate(session):
    """Return a current USD/RUB rate; never silently invent a conversion rate."""
    configured = os.getenv('USD_RUB_RATE', '').strip()
    if configured:
        rate = float(configured)
        if 20 <= rate <= 300:
            return rate
        raise RuntimeError('USD_RUB_RATE вне допустимого диапазона 20..300')
    async with session.get('https://open.er-api.com/v6/latest/USD') as resp:
        if resp.status != 200:
            raise RuntimeError(f'FX HTTP {resp.status}')
        payload = await resp.json(content_type=None)
    rate = float((payload.get('rates') or {}).get('RUB') or 0)
    if not 20 <= rate <= 300:
        raise RuntimeError('Не удалось получить достоверный курс USD/RUB')
    return rate


async def populate_upgrade_catalog():
    """Create the fixed 1000-item LIS-SKINS snapshot once.

    The JSON export is a price snapshot, so the database becomes the source of
    truth after the first successful import. Version v12 stores RUB prices (1 Moon = 1 RUB), 1000 upgrade targets in the 25–20,000 Moon range, plus real case-only skins in the 10–24.99 Moon range. The parser accepts both list-style
    rows and the keyed-object format used by LIS-SKINS price exports.
    """
    try:
        async with aiosqlite.connect(DB_PATH, timeout=30) as con:
            cur = await con.execute("""
                SELECT COUNT(*) FROM upgrade_catalog
                WHERE price_cents BETWEEN 2500 AND 2000000
                  AND market_hash_name NOT LIKE 'DOTA2::%'
                  AND TRIM(COALESCE(display_name,''))<>''
                  AND price_text = 'LIS-SKINS fixed RUB v12'
            """)
            existing = int((await cur.fetchone())[0] or 0)
            low_cur = await con.execute("""
                SELECT COUNT(*) FROM upgrade_catalog
                WHERE price_cents BETWEEN 1000 AND 2499
                  AND price_text = 'LIS-SKINS fixed RUB v12'
            """)
            low_count = int((await low_cur.fetchone())[0] or 0)
        # Old snapshots used USD values directly as JAKONI Moon. Rebuild that
        # snapshot once into RUB-based fixed prices; the v11 marker prevents
        # repeated rebuilds after the new 25–20,000 Moon snapshot is imported.
        if existing == 1000 and low_count >= 20:
            return

        url = 'https://lis-skins.com/market_export_json/csgo.json'
        timeout = aiohttp.ClientTimeout(total=120, connect=20, sock_read=90)
        headers = {
            'User-Agent': 'Mozilla/5.0 (compatible; JAKONI-LIS-SNAPSHOT/2.0)',
            'Accept': 'application/json,text/plain,*/*'
        }
        async with aiohttp.ClientSession(timeout=timeout, headers=headers) as session:
            async with session.get(url) as resp:
                if resp.status != 200:
                    raise RuntimeError(f'LIS-SKINS export HTTP {resp.status}')
                payload = await resp.json(content_type=None)

        # LIS price exports may be either a list of rows or an object keyed by
        # market_hash_name. Preserve the key because the keyed format can omit
        # the name inside each value.
        raw_rows = []
        if isinstance(payload, list):
            raw_rows = payload
        elif isinstance(payload, dict):
            for container_key in ('data', 'items', 'prices', 'skins'):
                container = payload.get(container_key)
                if isinstance(container, list):
                    raw_rows.extend(container)
                elif isinstance(container, dict):
                    for k, v in container.items():
                        if isinstance(v, dict):
                            row = dict(v)
                            row.setdefault('market_hash_name', k)
                            raw_rows.append(row)
                        elif isinstance(v, (int, float, str)):
                            raw_rows.append({'market_hash_name': k, 'price': v})
            if not raw_rows:
                for k, v in payload.items():
                    if isinstance(v, dict):
                        row = dict(v)
                        row.setdefault('market_hash_name', k)
                        raw_rows.append(row)
                    elif isinstance(v, (int, float, str)):
                        raw_rows.append({'market_hash_name': k, 'price': v})

        if not raw_rows:
            raise RuntimeError('LIS-SKINS export returned an empty/unknown format')

        # LIS-SKINS grouped exports are USD price snapshots. Convert once to
        # RUB and store the converted value as JAKONI Moon (1 Moon = 1 RUB).
        # The conversion rate is captured together with the snapshot, so the
        # 1000 prices remain fixed afterwards.
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=25), headers=headers) as fx_session:
            usd_rub = await _fetch_usd_rub_rate(fx_session)

        def price_to_moon_cents(v, currency='USD'):
            if v is None or isinstance(v, bool):
                return None
            text = str(v).strip().replace('\u00a0',' ').replace('$','').replace('USD','').replace('₽','').replace('RUB','').strip()
            if not text:
                return None
            text = text.replace(' ', '').replace(',', '.')
            try:
                value = float(text)
            except Exception:
                return None
            cur = str(currency or 'USD').upper().strip()
            # The grouped export is normally in USD minor units. Accept both
            # minor-unit integers (e.g. 2292 = $22.92) and decimal USD (22.92).
            if cur in ('RUB','RUR'):
                rub = value / 100.0 if value > 10000 else value
            else:
                # The public grouped export is normally decimal USD (e.g. 49.38).
                # Treat very large integer values as minor units only when they have
                # no decimal point and are clearly in cents format.
                raw_text = str(v).strip()
                is_integer_text = re.fullmatch(r'\d+', raw_text.replace(' ', '')) is not None
                usd = (value / 100.0) if is_integer_text and value >= 1000 else value
                rub = usd * usd_rub
            if rub <= 0 or rub > 20000:
                return None
            return int(round(rub * 100))

        wear_re = re.compile(r'\s+\((Field-Tested|Battle-Scarred)\)$', re.I)
        banned_re = re.compile(r'^Souvenir\s+', re.I)
        banned_prefixes = (
            'sticker |', 'graffiti |', 'music kit |', 'key |', 'patch |',
            'agent |', 'charm |', 'tag |', 'tool |', 'case |', 'capsule |'
        )
        candidates = {}
        for row in raw_rows:
            if not isinstance(row, dict):
                continue
            name = str(row.get('market_hash_name') or row.get('market_hash') or row.get('name') or row.get('market_name') or '').strip()
            if not name or ' | ' not in name or banned_re.match(name):
                continue
            low = name.casefold()
            if any(low.startswith(w) for w in banned_prefixes):
                continue
            if not wear_re.search(name):
                continue

            # Prefer an actual average when the export/API provides one; otherwise
            # use the real current LIS-SKINS lowest ask from the grouped export.
            price_raw = None
            for key in ('avg_30d','average_30d','avg_price','average_price','avg_7d','average','price','min_price','lowest_price','lowest_ask','sell_price','amount','price_usd','usd_price'):
                if row.get(key) is not None:
                    price_raw = row.get(key)
                    break
            row_currency = row.get('currency') or row.get('price_currency') or row.get('currency_code') or 'USD'
            price = price_to_moon_cents(price_raw, row_currency)
            if price is None or not 1000 <= price <= 2000000:
                continue

            image = str(row.get('image') or row.get('image_url') or row.get('icon_url') or row.get('icon') or row.get('thumbnail') or '').strip()
            if image.startswith('//'):
                image = 'https:' + image
            if image and not image.startswith(('https://','http://','/static/')):
                image = ''

            display = name
            key = normalize_item_name(name)
            # Image is optional at import time. We can resolve missing artwork
            # later through the Steam image proxy without blocking the 1000-row snapshot.
            candidates.setdefault(key, (name, display, image, price))

        if len(candidates) < 1000:
            raise RuntimeError(
                f'LIS-SKINS export contains only {len(candidates)} valid unique Field-Tested/Battle-Scarred skins; 1000 required'
            )

        # Keep exactly 1000 real upgrade targets in the 25–20,000 range.
        # Also retain all qualifying 10–24.99 skins as case-only catalogue rows.
        ordered = sorted(
            (x for x in candidates.values() if 2500 <= x[3] <= 2000000),
            key=lambda x: (x[3], normalize_item_name(x[1]))
        )
        case_only = sorted(
            (x for x in candidates.values() if 1000 <= x[3] < 2500),
            key=lambda x: (x[3], normalize_item_name(x[1]))
        )
        if len(ordered) < 1000:
            raise RuntimeError(f'В экспорте найдено только {len(ordered)} подходящих апгрейд-скинов; нужно 1000')
        if len(case_only) < 20:
            raise RuntimeError(f'В экспорте найдено только {len(case_only)} реальных скинов 10–24.99 🌑 для кейсов; нужно минимум 20')
        last = len(ordered) - 1
        indexes = [round(i * last / 999) for i in range(1000)]
        selected = [ordered[i] for i in indexes]
        now = time.time()
        entries = [(name, display, image, price, 'LIS-SKINS fixed RUB v12', now) for name, display, image, price in selected]
        entries.extend(
            (name, display, image, price, 'LIS-SKINS fixed RUB v12', now)
            for name, display, image, price in case_only
        )

        async with aiosqlite.connect(DB_PATH, timeout=30) as con:
            await con.execute('BEGIN IMMEDIATE')
            await con.execute('DELETE FROM upgrade_catalog')
            await con.executemany("""INSERT INTO upgrade_catalog
                (market_hash_name,display_name,image_url,price_cents,price_text,fetched_at)
                VALUES(?,?,?,?,?,?)""", entries)
            await con.commit()
        _catalog_images.clear()
        _catalog_loaded_at = 0
        print(f'[JAKONI] Fixed LIS-SKINS catalog created: {len(selected)} upgrade skins plus {len(case_only)} case-only skins.')
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        print(f'[JAKONI] LIS-SKINS one-time catalog load failed; existing snapshot preserved: {type(exc).__name__}: {exc}')


async def ensure_paid_case_catalog():
    """Build paid cases only from the fixed real-price LIS-SKINS snapshot.

    Each drop keeps the actual catalog price. The requested case bands control
    which real skins are selected; no synthetic/fallback price is ever assigned.
    """
    global CASES
    if getattr(ensure_paid_case_catalog, '_ready', False):
        return
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        cur = await con.execute("""
            SELECT market_hash_name, display_name, image_url, price_cents
            FROM upgrade_catalog
            WHERE price_cents BETWEEN 400 AND 1500
              AND market_hash_name NOT LIKE 'DOTA2::%'
              AND market_hash_name NOT LIKE 'StatTrak%'
              AND market_hash_name NOT LIKE 'Souvenir%'
            ORDER BY price_cents ASC, display_name COLLATE NOCASE ASC
        """)
        rows = await cur.fetchall()
    if len(rows) < 100:
        return

    # (id, name, emoji, case price, color, premium band, mid band, ordinary band, art)
    specs = [
        ('starter','ПЕРВЫЙ ДРОП','🟣',4200,'#8065ff',(70,80),(50,70),(5,30),'case1.png'),
        ('bronze','БРОНЗОВЫЙ РЕЙД','🥉',8700,'#b9784b',(135,150),(90,110),(10,50),'case2.png'),
        ('silver','СЕРЕБРЯНЫЙ АРСЕНАЛ','🥈',18000,'#9aa7c7',(315,350),(160,200),(40,120),'case3.png'),
        ('gold','ЗОЛОТОЙ СЕЙФ','🥇',36000,'#e7b85c',(630,700),(430,500),(80,260),'case4.png'),
        ('platinum','ПЛАТИНОВЫЙ КОНТРАКТ','💠',95000,'#6ed8e7',(1620,1800),(1080,1320),(330,700),'case5.png'),
        ('diamond','АЛМАЗНЫЙ УРОВЕНЬ','💎',140000,'#67c9ff',(1980,2200),(1260,1540),(330,900),'case6.png'),
        ('elite','ЭЛИТНЫЙ ЛУТ','👑',390000,'#e58bff',(6300,7000),(2700,3300),(600,1200),'case7.png'),
    ]

    def pick_band(pool, lo, hi, count, used):
        band=[r for r in pool if lo*100 <= int(r[3]) <= hi*100 and r[0] not in used]
        band.sort(key=lambda r: (int(r[3]), normalize_item_name(r[1] or r[0])))
        # A 1000-item representative snapshot can have fewer than 12 skins in
        # a narrow low-price tier. Fill the shortage with the nearest real
        # catalogue prices; never invent or rewrite a skin price.
        if len(band) < count:
            midpoint = (lo + hi) / 2 * 100
            expanded = [r for r in pool if r[0] not in used and r not in band]
            expanded.sort(key=lambda r: (abs(int(r[3]) - midpoint), int(r[3]), normalize_item_name(r[1] or r[0])))
            band.extend(expanded[:count-len(band)])
        if len(band) < count:
            return []
        if count == 1:
            return [band[len(band)//2]]
        # Spread the picks over the preferred band first, then the nearest
        # fallback records if that band did not contain enough unique skins.
        preferred=[r for r in band if lo*100 <= int(r[3]) <= hi*100]
        fallback=[r for r in band if r not in preferred]
        if len(preferred) >= count:
            source=preferred
        else:
            source=preferred + fallback
        if len(source) <= count:
            return source[:count]
        chosen=[source[round(i*(len(source)-1)/(count-1))] for i in range(count)]
        out=[]; seen=set()
        for r in chosen:
            if r[0] not in seen and r[0] not in used:
                seen.add(r[0]); out.append(r)
        if len(out)<count:
            for r in source:
                if r[0] not in seen and r[0] not in used:
                    seen.add(r[0]); out.append(r)
                    if len(out)==count: break
        return out if len(out)==count else []

    rebuilt=[]
    for cid,name,emoji,case_price,color,premium,mid,ordinary,art in specs:
        used=set()
        picks=[]
        picks += pick_band(rows, *premium, 1, used)
        used.update(r[0] for r in picks)
        picks += pick_band(rows, *mid, 2, used)
        used.update(r[0] for r in picks)
        picks += pick_band(rows, *ordinary, 12, used)
        if len(picks) < 15:
            raise HTTPException(503, f'Не удалось найти 15 реальных уникальных скинов в заданных диапазонах для {name}')
        items=[(str(r[1] or r[0]), 'Skin', int(r[3]), int(r[3])) for r in picks]
        rebuilt.append({
            'id':cid,'case_image_url':{'bronze':'/static/assets/cases/case-bronze.png','silver':'/static/assets/cases/case-silver.png','gold':'/static/assets/cases/case-gold.png'}.get(cid, f'/static/cases/{art}'),'name':name,'emoji':emoji,
            'case_market_name':'','price':case_price,'lo':ordinary[0]*100,'hi':premium[1]*100,
            'color':color,'items':items
        })

    farm=next((c for c in CASES if c.get('id')=='farm'), None)
    jackpot=next((c for c in CASES if c.get('id')=='jackpot'), None)
    CASES=rebuilt + ([jackpot] if jackpot else []) + ([farm] if farm else [])
    ensure_paid_case_catalog._ready=True
    print(f'[JAKONI] Paid case catalog ready: {len(rebuilt)} cases, real fixed prices from LIS-SKINS.')


# =========================================================
# UPGRADE TARGETS
# =========================================================

@app.get('/api/upgrade/targets')
async def upgrade_targets(user=Depends(authorized_user)):
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        cur = await con.execute('''
            SELECT market_hash_name, display_name, price_cents, price_text, image_url
            FROM upgrade_catalog
            WHERE price_cents BETWEEN 2500 AND 2000000
              AND market_hash_name NOT LIKE 'DOTA2::%'
              AND market_hash_name NOT LIKE 'Sticker |%'
              AND market_hash_name NOT LIKE 'Graffiti |%'
              AND market_hash_name NOT LIKE 'Music Kit |%'
              AND market_hash_name NOT LIKE 'Agent |%'
              AND market_hash_name NOT LIKE 'Patch |%'
              AND (market_hash_name LIKE '%(Field-Tested)' OR market_hash_name LIKE '%(Battle-Scarred)')
            ORDER BY price_cents ASC, display_name COLLATE NOCASE ASC
            LIMIT 1000
        ''')
        rows = await cur.fetchall()
    count = len(rows)
    if count == 0 and (_upgrade_population_task is not None and not _upgrade_population_task.done()):
        # Give the already-running one-time snapshot a chance to finish instead
        # of forcing the user to close/reopen the Mini App.
        try:
            await asyncio.wait_for(asyncio.shield(_upgrade_population_task), timeout=12)
        except Exception:
            pass
        async with aiosqlite.connect(DB_PATH, timeout=30) as con:
            cur = await con.execute('''
                SELECT market_hash_name, display_name, price_cents, price_text, image_url
                FROM upgrade_catalog
                WHERE price_cents BETWEEN 2500 AND 2000000
                  AND market_hash_name NOT LIKE 'DOTA2::%'
                  AND market_hash_name NOT LIKE 'Sticker |%'
                  AND market_hash_name NOT LIKE 'Graffiti |%'
                  AND market_hash_name NOT LIKE 'Music Kit |%'
                  AND market_hash_name NOT LIKE 'Agent |%'
                  AND market_hash_name NOT LIKE 'Patch |%'
              AND (market_hash_name LIKE '%(Field-Tested)' OR market_hash_name LIKE '%(Battle-Scarred)')
                ORDER BY price_cents ASC, display_name COLLATE NOCASE ASC
                ''')
            rows = await cur.fetchall()
        count=len(rows)
    image_map = await load_image_catalog()
    target_rows=[]
    for r in rows:
        image=(r[4] or '').strip() or image_map.get(normalize_item_name(r[0]), '') or image_map.get(normalize_item_name(r[1] or r[0]), '')
        if image and not image.startswith('/static/'):
            image = '/api/skin-image?name=' + quote(str(r[0]), safe='')
        if not image:
            image = '/api/skin-image?name=' + quote(str(r[0]), safe='')
        target_rows.append({'name':r[0],'display_name':r[1],'value_cents':int(r[2]),'price_text':r[3],'image_url':image,'price_source':'lis_skins_fixed_rub'})
    return {'targets':target_rows,'catalog_count':len(target_rows),'catalog_goal':len(target_rows),'catalog_loading': (_upgrade_population_task is not None and not _upgrade_population_task.done()), 'catalog_partial':False}


# =========================================================
# UPGRADE
# =========================================================

@app.post('/api/upgrade')
async def upgrade(
    payload: dict,
    user=Depends(authorized_user)
):
    uid = int(user['id'])

    src = int(payload.get('item_id', 0))
    target = str(payload.get('target_name', ''))
    add_balance = int(payload.get('add_balance_cents', 0) or 0)
    if add_balance < 0 or add_balance > 10000000:
        raise HTTPException(400, 'Некорректная дополнительная ставка')

    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        cur = await con.execute(
            'SELECT display_name, price_cents, image_url FROM upgrade_catalog WHERE market_hash_name=?',
            (target,)
        )
        target_item = await cur.fetchone()

    if not target_item:
        raise HTTPException(404, 'Целевой предмет не найден в зафиксированном каталоге')

    # Используем неизменяемый снимок Steam из upgrade_catalog.
    target_display_name = target_item[0]
    target_value = int(target_item[1])
    image = target_item[2] or await get_catalog_image(target)
    if image and not image.startswith('/static/skins/'):
        image = await cache_skin_image(image, target_display_name)
    price_source = 'fixed_catalog'

    # Upgrade target prices are stored in cents: 25 Moon = 2500,
    # 20,000 Moon = 2,000,000. Keep this server-side validation in sync
    # with the full catalog range exposed by /api/upgrade/targets.
    if target_value < 2500 or target_value > 2000000:
        raise HTTPException(
            400,
            'Для апгрейда доступны цели стоимостью от 25 до 20000 JAKONI Moon'
        )

    async with aiosqlite.connect(DB_PATH, timeout=30) as con:

        await con.execute('BEGIN IMMEDIATE')

        cur = await con.execute(
            '''
            SELECT
                id,
                item_name,
                value_cents
            FROM user_inventory
            WHERE id=?
            AND user_id=?
            AND status='available'
            ''',
            (src, uid)
        )

        item = await cur.fetchone()

        if not item:
            await con.rollback()

            raise HTTPException(
                404,
                'Предмет не найден или уже использован'
            )

        if target_value <= int(item[2]):
            await con.rollback()
            raise HTTPException(400, 'Целевой скин должен быть дороже исходного')

        cur = await con.execute('SELECT balance_cents FROM users WHERE user_id=?', (uid,))
        balance_row = await cur.fetchone()
        if not balance_row or int(balance_row[0] or 0) < add_balance:
            await con.rollback()
            raise HTTPException(400, 'Недостаточно лун для дополнительной ставки')

        effective_stake = int(item[2]) + add_balance
        multiplier = target_value / max(1, effective_stake)
        # One consistent, transparent formula: chance = 90% / payout multiplier.
        # A 1.8x target has exactly 50% chance; 2.43x has about 37%.
        raw_chance = (effective_stake * UPGRADE_TARGET_RTP / target_value) * 100
        # Strict server-side ceiling: even very small multipliers cannot exceed 60%.
        chance_bps = max(1, min(6000, int(round(raw_chance * 100))))
        chance = round(chance_bps / 100, 2)

        # Result is generated only on the server using cryptographic randomness.
        win = secrets.randbelow(10000) < chance_bps
        # The Lucky sector is spawned on 1 in 20 spins. It is not a guaranteed
        # win: the regular server-side win roll still decides whether the wheel
        # reaches a winning segment. If both conditions are true, reward value
        # is doubled while the actual skin remains the same.
        lucky_sector = (secrets.randbelow(20) == 0)
        lucky = bool(win and lucky_sector)
        credited_target_value = target_value * (2 if lucky else 1)

        if add_balance:
            await con.execute('UPDATE users SET balance_cents=balance_cents-? WHERE user_id=?', (add_balance, uid))
            await con.execute('INSERT INTO ledger(user_id,amount_cents,reason) VALUES(?,?,?)', (uid, -add_balance, 'Дополнительная ставка на апгрейд'))

        await con.execute(
            '''
            UPDATE user_inventory
            SET status='consumed'
            WHERE id=?
            ''',
            (src,)
        )

        new_id = None

        if win:

            cur = await con.execute(
                '''
                INSERT INTO user_inventory
                (
                    user_id,
                    item_name,
                    item_image,
                    value_cents,
                    status,
                    source
                )
                VALUES(?,?,?,?,?,?)
                ''',
                (
                    uid,
                    target_display_name,
                    image,
                    credited_target_value,
                    'available',
                    f'upgrade:{price_source}'
                )
            )

            new_id = cur.lastrowid

            await con.execute(
                '''
                INSERT INTO drop_feed
                (
                    user_id,
                    display_name,
                    item_name,
                    item_value,
                    item_image
                )
                VALUES(?,?,?,?,?)
                ''',
                (
                    uid,
                    user.get('first_name', 'Игрок'),
                    target_item[0],
                    credited_target_value,
                    image
                )
            )

        await con.execute(
            'INSERT INTO economy_events(user_id,event_type,amount_cents,details_json,created_at) VALUES(?,?,?,?,?)',
            (uid, 'upgrade_attempt', int(item[2]), json.dumps({'target_value_cents': target_value, 'chance_percent': chance, 'add_balance_cents': add_balance, 'win': win, 'lucky_sector': lucky_sector, 'lucky': lucky, 'credited_value_cents': credited_target_value}, ensure_ascii=False), time.time())
        )

        await con.execute(
            '''
            INSERT INTO game_actions(
                user_id,
                game,
                amount,
                detail
            )
            VALUES(?,?,?,?)
            ''',
            (
                uid,
                'upgrade',
                0,
                json.dumps(
                    {
                        'source': item[1],
                        'target': target,
                        'chance': chance,
                        'add_balance_cents': add_balance,
                        'win': win,
                        'lucky_sector': lucky_sector,
                        'lucky': lucky,
                        'credited_value_cents': credited_target_value,
                        'price_source': price_source
                    },
                    ensure_ascii=False
                )
            )
        )

        if not win:
            feature_cfg = await feature_settings(con)
            cashback = int(int(item[2]) * int(feature_cfg['safe_cashback_percent']) / 100)
            if cashback > 0:
                await con.execute('INSERT INTO app_safe_balances(user_id,balance_cents,updated_at) VALUES(?,?,?) ON CONFLICT(user_id) DO UPDATE SET balance_cents=balance_cents+excluded.balance_cents,updated_at=excluded.updated_at', (uid, cashback, time.time()))

        await con.commit()

    target_result = None

    if win:
        target_result = {
            'id': new_id,
            'name': target,
            'display_name': target_display_name,
            'image_url': image,
            'value_cents': credited_target_value,
            'base_value_cents': target_value,
            'lucky': lucky,
            'price_source': price_source
        }

    return {
        'ok': True,
        'win': win,
        'chance': chance,
        'lucky_sector': lucky_sector,
        'lucky': lucky,
        'add_balance_cents': add_balance,
        'target': target if win else None,
        'target_item': target_result,
        'item_id': new_id,
        'price_source': price_source,
        'message': (
            ('🍀 LUCKY UPGRADE! Награда x2!' if lucky else 'Апгрейд успешен!')
            if win
            else 'Не повезло — предмет потерян.'
        )
    }


# =========================================================
# MYSTERY UPGRADE — server-authoritative random skin, target RTP ~60%
# Output value is always between 0.2x and 3.0x the input item.
# =========================================================
@app.post('/api/upgrade/mystery')
async def mystery_upgrade(payload: dict, user=Depends(authorized_user)):
    uid = int(user['id'])
    src = int(payload.get('item_id', 0) or 0)

    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        await con.execute('BEGIN IMMEDIATE')
        cur = await con.execute(
            "SELECT id,item_name,item_image,value_cents FROM user_inventory "
            "WHERE id=? AND user_id=? AND status='available'",
            (src, uid)
        )
        source = await cur.fetchone()
        if not source:
            await con.rollback()
            raise HTTPException(404, 'Предмет не найден или уже используется')
        source_value = int(source[3] or 0)
        if source_value <= 0:
            await con.rollback()
            raise HTTPException(400, 'У этого предмета некорректная стоимость')
        # Mystery Upgrade has a 30 🌑 minimum ONLY for the input item.
        # The output remains eligible from 0.2x, even when it is below 30 🌑.
        if source_value < 3000:
            await con.rollback()
            raise HTTPException(400, 'Для Mystery Upgrade нужен исходный предмет стоимостью от 30 🌑. Результат может быть дешевле 30 🌑.')

        cur = await con.execute(
            """SELECT market_hash_name,display_name,price_cents,image_url
               FROM upgrade_catalog
               WHERE price_cents BETWEEN ? AND ?
                 AND market_hash_name NOT LIKE 'DOTA2::%'
               ORDER BY price_cents""",
            ((source_value + 4) // 5, int(source_value * 3.0))
        )
        catalog_rows = await cur.fetchall()
        if not catalog_rows:
            await con.rollback()
            raise HTTPException(503, 'В каталоге пока нет подходящих предметов для Mystery Upgrade')

        # Probability mass (sum=10000). Midpoints are selected to target ~60% RTP:
        # 61% x0.30 + 15% x0.65 + 10% x0.95 + 11% x1.35 + 2% x2.40 + 1% x2.90 ~= 60.1%.
        tiers = [
            (0.20, 0.50, 0.30, 6100),
            (0.50, 0.90, 0.65, 1500),
            (0.90, 1.00, 0.95, 1000),
            (1.00, 1.80, 1.35, 1100),
            (1.80, 2.70, 2.40, 200),
            (2.70, 3.00, 2.90, 100),
        ]
        available_tiers = []
        for low, high, midpoint, weight in tiers:
            bucket = [r for r in catalog_rows if low <= (int(r[2]) / source_value) <= high]
            if bucket:
                # Pick randomly among the closest five market entries to the tier midpoint.
                bucket.sort(key=lambda r: abs((int(r[2]) / source_value) - midpoint))
                near = bucket[:min(5, len(bucket))]
                available_tiers.append((secrets.choice(near), weight))
        if not available_tiers:
            # Boundary-safe fallback: nearest real catalogue item, still within 0.2x..3x.
            catalog_rows.sort(key=lambda r: abs((int(r[2]) / source_value) - 0.60))
            chosen = catalog_rows[0]
            available_tiers = [(chosen, 10000)]

        total_weight = sum(w for _, w in available_tiers)
        roll = secrets.randbelow(total_weight)
        chosen = available_tiers[-1][0]
        acc = 0
        for row, weight in available_tiers:
            acc += weight
            if roll < acc:
                chosen = row
                break

        target_name, target_display, target_value, target_image = chosen
        target_value = int(target_value)
        ratio = target_value / source_value
        if ratio < 0.20 or ratio > 3.00:
            await con.rollback()
            raise HTTPException(500, 'Результат вышел за допустимый диапазон Mystery Upgrade')

        # Estimate expected RTP for this catalog snapshot, after removing unavailable tiers.
        expected_rtp = sum((int(r[2]) / source_value) * w for r, w in available_tiers) / total_weight * 100
        await con.execute(
            "UPDATE user_inventory SET status='consumed' WHERE id=? AND user_id=? AND status='available'",
            (src, uid)
        )
        # Keep the game transaction independent from external image services.
        # A slow/unavailable image host must never fail a paid Mystery roll.
        image = (target_image or '').strip()
        cur = await con.execute(
            """INSERT INTO user_inventory(user_id,item_name,item_image,value_cents,status,source)
               VALUES(?,?,?,?, 'available','mystery_upgrade')""",
            (uid, target_display or target_name, image or '', target_value)
        )
        new_id = cur.lastrowid
        await con.execute(
            "INSERT INTO drop_feed(user_id,display_name,item_name,item_value,item_image) VALUES(?,?,?,?,?)",
            (uid, user.get('first_name', 'Игрок'), target_display or target_name, target_value, image or '')
        )
        details = {
            'mode': 'mystery', 'source_item': source[1], 'source_value_cents': source_value,
            'target': target_name, 'target_value_cents': target_value,
            'multiplier': round(ratio, 4), 'expected_rtp_percent': round(expected_rtp, 2),
            'win': True
        }
        await con.execute(
            'INSERT INTO economy_events(user_id,event_type,amount_cents,details_json,created_at) VALUES(?,?,?,?,?)',
            (uid, 'mystery_upgrade', source_value, json.dumps(details, ensure_ascii=False), time.time())
        )
        await con.execute(
            'INSERT INTO game_actions(user_id,game,amount,detail) VALUES(?,?,?,?)',
            (uid, 'mystery_upgrade', 0, json.dumps(details, ensure_ascii=False))
        )
        if target_value < source_value:
            feature_cfg = await feature_settings(con)
            cashback = int(source_value * int(feature_cfg['safe_cashback_percent']) / 100)
            if cashback > 0:
                await con.execute('INSERT INTO app_safe_balances(user_id,balance_cents,updated_at) VALUES(?,?,?) ON CONFLICT(user_id) DO UPDATE SET balance_cents=balance_cents+excluded.balance_cents,updated_at=excluded.updated_at', (uid, cashback, time.time()))
        await con.commit()

    return {
        'ok': True,
        'mode': 'mystery',
        'source_value_cents': source_value,
        'item_id': new_id,
        'target_item': {
            'id': new_id, 'name': target_name, 'display_name': target_display or target_name,
            'image_url': image or '', 'value_cents': target_value,
            'multiplier': round(ratio, 4)
        },
        'multiplier': round(ratio, 4),
        'expected_rtp_percent': round(expected_rtp, 2),
        'message': 'Mystery Upgrade завершён'
    }


# =========================================================
# CONTRACTS
# =========================================================

@app.get('/api/contracts/catalog')
async def contracts_catalog(user=Depends(authorized_user)):
    uid = int(user['id'])
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        cur = await con.execute("""SELECT id,item_name,item_image,value_cents FROM user_inventory
            WHERE user_id=? AND status='available' ORDER BY value_cents ASC""", (uid,))
        rows = await cur.fetchall()
    return {'items':[{'id':r[0],'name':r[1],'image':r[2] or '', 'value_cents':int(r[3])} for r in rows]}


@app.post('/api/contracts/create')
async def create_contract(payload: dict, user=Depends(authorized_user)):
    uid = int(user['id'])
    raw = payload.get('item_ids') or []
    contract_type = str(payload.get('contract_type') or 'standard').lower()
    if contract_type not in ('standard','x5','x10'):
        raise HTTPException(400, 'Выбери один из трёх видов контракта')
    if not isinstance(raw,list) or len(raw) != 5:
        raise HTTPException(400, 'Для контракта выбери ровно 5 скинов')
    try: ids = list(dict.fromkeys(int(x) for x in raw))
    except Exception: raise HTTPException(400, 'Некорректный список предметов')
    if len(ids) != 5 or len(ids) != len(raw):
        raise HTTPException(400, 'Нужно выбрать 5 разных предметов без повторов')
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        await con.execute('BEGIN IMMEDIATE')
        marks=','.join('?' for _ in ids)
        cur=await con.execute(f"SELECT id,item_name,item_image,value_cents FROM user_inventory WHERE user_id=? AND status='available' AND id IN ({marks})",[uid,*ids])
        items=await cur.fetchall()
        if len(items)!=len(ids):
            await con.rollback(); raise HTTPException(409,'Один из скинов уже недоступен')
        total=sum(int(x[3]) for x in items)
        if total<=0:
            await con.rollback(); raise HTTPException(400,'Сумма контракта должна быть больше нуля')
        # Серверное распределение: 80% — 0.5–0.8x, 19% — 1.1–1.5x,
        # 1% — возврат 0.9–1.0x. Применяется ко всем трём типам контрактов.
        roll=secrets.randbelow(10000)
        if roll < 8000:
            multiplier=random.uniform(0.50,0.80)
            band='80% — 0.5–0.8x'
        elif roll < 9900:
            multiplier=random.uniform(1.10,1.50)
            band='19% — 1.1–1.5x'
        else:
            multiplier=random.uniform(0.90,1.00)
            band='1% — 0.9–1.0x'
        chance_text=band + ' · распределение одинаковое для выбранного режима'
        target=max(1,int(round(total*multiplier)))
        # Берём ближайший реальный предмет по цене. Фактический множитель возвращаем клиенту,
        # чтобы не выдавать рыночную оценку за гарантированно точную сумму.
        cur=await con.execute("""SELECT market_hash_name,display_name,image_url,price_cents
            FROM upgrade_catalog WHERE price_cents BETWEEN 1000 AND 200000
            AND market_hash_name NOT LIKE 'DOTA2::%' ORDER BY ABS(price_cents-?) LIMIT 1""",(target,))
        chosen=await cur.fetchone()
        if not chosen:
            await con.rollback(); raise HTTPException(503,'Каталог скинов пока загружается. Попробуй чуть позже.')
        out_name,out_image,out_value=chosen[1] or chosen[0],chosen[2] or '',int(chosen[3])
        await con.execute(f"UPDATE user_inventory SET status='contract_used' WHERE user_id=? AND id IN ({marks})",[uid,*ids])
        cur=await con.execute("INSERT INTO user_inventory(user_id,item_name,item_image,value_cents,status,source) VALUES(?,?,?,?, 'available','contract')",(uid,chosen[0],out_image,out_value))
        await con.execute("INSERT INTO contract_history(user_id,input_value_cents,output_name,output_image,output_value_cents,created_at) VALUES(?,?,?,?,?,?)",(uid,total,out_name,out_image,out_value,time.time()))
        detail={'items':ids,'output':out_name,'output_value_cents':out_value,'contract_type':contract_type,'target_multiplier':multiplier,'chance':'Скрыто'}
        await con.execute("INSERT INTO game_actions(user_id,game,amount,detail) VALUES(?,?,?,?)",(uid,'contract',-total,json.dumps(detail,ensure_ascii=False)))
        await con.commit()
    return {'ok':True,'contract_type':contract_type,'target_multiplier':multiplier,'actual_multiplier':round(out_value/total,4),'input_value_cents':total,'item':{'id':cur.lastrowid,'name':out_name,'image':out_image,'value_cents':out_value}}


# =========================================================
# STEAM TRADE URL
# =========================================================

class TradeLink(BaseModel):
    url: str



@app.post('/api/settings/telegram-notifications')
async def set_telegram_notifications(payload:dict, user=Depends(authorized_user)):
    uid=int(user['id'])
    enabled=bool(payload.get('enabled', False))
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        await con.execute("""INSERT OR IGNORE INTO user_settings(user_id,steam_trade_url)
            VALUES(?, '')""",(uid,))
        await con.execute("UPDATE user_settings SET telegram_notifications=? WHERE user_id=?",(1 if enabled else 0,uid))
        await con.commit()
    return {'ok':True,'enabled':enabled,'message':'Оповещения включены' if enabled else 'Оповещения выключены'}


@app.post('/api/settings/snow')
async def save_snow_setting(payload: dict, user=Depends(authorized_user)):
    enabled = 1 if bool(payload.get('enabled', True)) else 0
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        await con.execute('INSERT INTO user_settings(user_id,steam_trade_url,snow_enabled) VALUES(?,?,?) ON CONFLICT(user_id) DO UPDATE SET snow_enabled=excluded.snow_enabled', (int(user['id']), '', enabled))
        await con.commit()
    return {'ok': True, 'snow_enabled': bool(enabled)}


@app.get('/api/settings/preferences')
async def get_user_preferences(user=Depends(authorized_user)):
    uid=int(user['id'])
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        cur=await con.execute('SELECT reminders_enabled,light_mode,sound_enabled,language FROM user_settings WHERE user_id=?',(uid,))
        row=await cur.fetchone()
    return {'reminders_enabled':bool(row[0]) if row else True,'light_mode':bool(row[1]) if row else False,
            'sound_enabled':bool(row[2]) if row else True,'language':str(row[3] or 'ru') if row else 'ru'}

@app.put('/api/settings/preferences')
async def update_user_preferences(payload:dict,user=Depends(authorized_user)):
    uid=int(user['id']); language=str(payload.get('language','ru')).lower()
    if language not in ('ru','en'): raise HTTPException(400,'Unsupported language')
    reminders=1 if bool(payload.get('reminders_enabled',True)) else 0
    light=1 if bool(payload.get('light_mode',False)) else 0
    sound=1 if bool(payload.get('sound_enabled',True)) else 0
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        await con.execute('''INSERT INTO user_settings(user_id,steam_trade_url,reminders_enabled,light_mode,sound_enabled,language)
            VALUES(?, '', ?, ?, ?, ?) ON CONFLICT(user_id) DO UPDATE SET reminders_enabled=excluded.reminders_enabled,
            light_mode=excluded.light_mode,sound_enabled=excluded.sound_enabled,language=excluded.language''',
            (uid,reminders,light,sound,language))
        await con.commit()
    return {'ok':True,'reminders_enabled':bool(reminders),'light_mode':bool(light),'sound_enabled':bool(sound),'language':language}


@app.get('/api/upgrade/settings')
async def get_upgrade_settings(user=Depends(authorized_user)):
    uid=int(user['id'])
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        cur=await con.execute('SELECT upgrade_preferred_chance FROM user_settings WHERE user_id=?',(uid,))
        row=await cur.fetchone()
    value=int(row[0] or 25) if row else 25
    return {'preferred_chance':max(1,min(60,value))}

@app.put('/api/upgrade/settings')
async def save_upgrade_settings(payload:dict,user=Depends(authorized_user)):
    uid=int(user['id'])
    try: value=int(payload.get('preferred_chance',25))
    except (TypeError,ValueError): raise HTTPException(400,'Укажи процент от 1 до 60')
    if value<1 or value>60: raise HTTPException(400,'Процент должен быть от 1 до 60')
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        await con.execute('''INSERT INTO user_settings(user_id,steam_trade_url,upgrade_preferred_chance) VALUES(?,?,?)
            ON CONFLICT(user_id) DO UPDATE SET upgrade_preferred_chance=excluded.upgrade_preferred_chance''',(uid,'',value))
        await con.commit()
    return {'ok':True,'preferred_chance':value}


@app.post('/api/trade-url')
async def save_trade_url(
    payload: TradeLink,
    user=Depends(authorized_user)
):
    url = payload.url.strip()

    if url and (
        len(url) > 500
        or not re.fullmatch(
            r'https://steamcommunity\.com/tradeoffer/new/'
            r'\?partner=\d+&token=[A-Za-z0-9_-]+',
            url
        )
    ):
        raise HTTPException(
            400,
            'Вставь корректную Steam Trade URL'
        )

    async with aiosqlite.connect(DB_PATH, timeout=30) as con:

        await con.execute(
            '''
            INSERT INTO user_settings(
                user_id,
                steam_trade_url
            )
            VALUES(?,?)

            ON CONFLICT(user_id)
            DO UPDATE SET
                steam_trade_url=excluded.steam_trade_url
            ''',
            (
                int(user['id']),
                url
            )
        )

        await con.commit()

    return {
        'ok': True,
        'url': url
    }


# =========================================================
# SELL INVENTORY ITEM
# =========================================================
@app.post('/api/inventory/sell')
async def sell_inventory_item(payload: dict, user=Depends(authorized_user)):
    uid = int(user['id'])
    item_id = int(payload.get('item_id', 0))
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        await con.execute('BEGIN IMMEDIATE')
        cur = await con.execute('''
            SELECT item_name, value_cents FROM user_inventory
            WHERE id=? AND user_id=? AND status='available'
        ''', (item_id, uid))
        item = await cur.fetchone()
        if not item:
            await con.rollback()
            raise HTTPException(404, 'Предмет недоступен для продажи')
        name, value = item
        await con.execute("UPDATE user_inventory SET status='sold' WHERE id=? AND user_id=?", (item_id, uid))
        await con.execute('UPDATE users SET balance_cents=balance_cents+?, total_earned_cents=total_earned_cents+? WHERE user_id=?', (value, value, uid))
        await con.execute('INSERT INTO ledger(user_id,amount_cents,reason) VALUES(?,?,?)', (uid, value, f'Продажа предмета: {name}'))
        await con.execute('INSERT INTO game_actions(user_id,game,amount,detail) VALUES(?,?,?,?)', (uid, 'sell', value, json.dumps({'item_id':item_id,'item':name}, ensure_ascii=False)))
        await con.commit()
    return {'ok': True, 'sold_cents': value, 'message': f'Предмет продан за {value/100:.2f} 🌑'}


@app.post('/api/inventory/sell-all')
async def sell_all_inventory(user=Depends(authorized_user)):
    uid = int(user['id'])
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        await con.execute('BEGIN IMMEDIATE')
        cur = await con.execute("SELECT id,item_name,value_cents FROM user_inventory WHERE user_id=? AND status='available'", (uid,))
        items = await cur.fetchall()
        if not items:
            await con.rollback()
            return {'ok': True, 'sold_count': 0, 'sold_cents': 0, 'message': 'Нет предметов для продажи'}
        total = sum(max(0, int(row[2] or 0)) for row in items)
        ids = [int(row[0]) for row in items]
        placeholders = ','.join('?' for _ in ids)
        await con.execute(f"UPDATE user_inventory SET status='sold' WHERE user_id=? AND status='available' AND id IN ({placeholders})", (uid, *ids))
        await con.execute('UPDATE users SET balance_cents=balance_cents+?, total_earned_cents=total_earned_cents+? WHERE user_id=?', (total,total,uid))
        await con.execute('INSERT INTO ledger(user_id,amount_cents,reason) VALUES(?,?,?)', (uid,total,f'Продажа всех предметов ({len(items)})'))
        await con.execute('INSERT INTO game_actions(user_id,game,amount,detail) VALUES(?,?,?,?)', (uid,'sell_all',total,json.dumps({'count':len(items),'ids':ids},ensure_ascii=False)))
        await con.commit()
    return {'ok':True,'sold_count':len(items),'sold_cents':total,'message':f'Продано предметов: {len(items)} · начислено {total/100:.2f} 🌑'}


# =========================================================
# WITHDRAW
# =========================================================

# Market.CSGO load protection: each API key has its own pacing lock.
# Workflows are queued instead of allowing bursts to overwhelm the upstream API.
WITHDRAW_WORKFLOW_LIMIT = 4
WITHDRAW_API_MIN_INTERVAL = 0.35
_market_withdraw_semaphore = asyncio.Semaphore(WITHDRAW_WORKFLOW_LIMIT)
_market_api_locks = {}
_market_api_last_calls = {}
_market_key_rr = 0
_market_key_rr_lock = asyncio.Lock()
_market_offer_cache = OrderedDict()
MARKET_OFFER_CACHE_TTL = 20
_MARKET_OFFER_CACHE_LIMIT = 256


def market_api_keys():
    """Return configured keys without exposing them to the client or logs."""
    return [key for key in (MARKETCSGO_API_KEY, MARKETCSGO_API_KEY_2) if key]


def market_key_for_slot(slot: int = 0):
    keys = market_api_keys()
    if not keys:
        return ''
    return keys[max(0, min(int(slot or 0), len(keys) - 1))]


async def choose_market_key_slot():
    """Round-robin assignment spreads new withdrawals across configured keys."""
    global _market_key_rr
    keys = market_api_keys()
    if not keys:
        raise HTTPException(503, 'Автоматический вывод временно недоступен: не настроен MarketCSGO API.')
    async with _market_key_rr_lock:
        slot = _market_key_rr % len(keys)
        _market_key_rr += 1
    return slot


async def market_request(method: str, params: dict, api_key: str = ''):
    """Rate-limited Market.CSGO request bound to one selected API key.

    Read endpoints retry transient errors. buy-for is never retried automatically
    because repeating a purchase after a timeout could create a duplicate order.
    """
    key = api_key or (market_api_keys()[0] if market_api_keys() else '')
    if not key:
        raise HTTPException(503, 'Автоматический вывод временно недоступен: не настроен MarketCSGO API.')
    query = dict(params)
    query['key'] = key
    timeout = aiohttp.ClientTimeout(total=22, connect=7)
    safe_to_retry = method in {
        'get-money', 'search-item-by-hash-name-specific',
        'get-buy-info-by-custom-id'
    }
    attempts = 3 if safe_to_retry else 1
    last_error = None
    lock = _market_api_locks.setdefault(key, asyncio.Lock())

    for attempt in range(attempts):
        async with lock:
            last_call = _market_api_last_calls.get(key, 0.0)
            wait_for = WITHDRAW_API_MIN_INTERVAL - (time.monotonic() - last_call)
            if wait_for > 0:
                await asyncio.sleep(wait_for)
            _market_api_last_calls[key] = time.monotonic()

        try:
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get(f'https://market.csgo.com/api/v2/{method}', params=query) as response:
                    data = await response.json(content_type=None)
                    if response.status == 200 and isinstance(data, dict):
                        return data
                    if response.status not in (429, 500, 502, 503, 504) or attempt + 1 >= attempts:
                        raise HTTPException(502, 'MarketCSGO временно не ответил корректно. Попробуй позже.')
                    last_error = f'HTTP {response.status}'
        except HTTPException:
            raise
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            last_error = type(exc).__name__
            if attempt + 1 >= attempts:
                raise HTTPException(502, 'Нет ответа от MarketCSGO. Результат операции будет дополнительно проверен.')
        if attempt + 1 < attempts:
            await asyncio.sleep(0.8 * (2 ** attempt))

    raise HTTPException(502, f'MarketCSGO временно недоступен ({last_error or "ошибка запроса"}).')


def parse_steam_trade_url(value: str):
    m = re.fullmatch(r'https://steamcommunity\.com/tradeoffer/new/\?partner=(\d+)&token=([A-Za-z0-9_-]+)', str(value or '').strip())
    if not m:
        raise HTTPException(400, 'Steam Trade URL некорректна. Сохрани ссылку заново в инвентаре.')
    return m.group(1), m.group(2)


async def ensure_market_withdrawals_schema(con):
    await con.execute("CREATE TABLE IF NOT EXISTS market_withdrawals (id INTEGER PRIMARY KEY AUTOINCREMENT, custom_id TEXT NOT NULL UNIQUE, item_id INTEGER NOT NULL, user_id INTEGER NOT NULL, hash_name TEXT NOT NULL, market_item_id TEXT NOT NULL DEFAULT '', price INTEGER NOT NULL DEFAULT 0, status TEXT NOT NULL DEFAULT 'processing', market_response TEXT NOT NULL DEFAULT '{}', created_at REAL NOT NULL, updated_at REAL NOT NULL, delivered_hash_name TEXT NOT NULL DEFAULT '')")
    cur = await con.execute('PRAGMA table_info(market_withdrawals)')
    columns = {row[1] for row in await cur.fetchall()}
    if 'delivered_hash_name' not in columns:
        await con.execute("ALTER TABLE market_withdrawals ADD COLUMN delivered_hash_name TEXT NOT NULL DEFAULT ''")
    if 'api_key_slot' not in columns:
        await con.execute("ALTER TABLE market_withdrawals ADD COLUMN api_key_slot INTEGER NOT NULL DEFAULT 0")
    for column, definition in (
        ('review_reason', "TEXT NOT NULL DEFAULT ''"),
        ('matched_accounts_json', "TEXT NOT NULL DEFAULT '[]'"),
        ('reviewed_by', 'INTEGER NOT NULL DEFAULT 0'),
        ('reviewed_at', 'REAL NOT NULL DEFAULT 0'),
    ):
        if column not in columns:
            await con.execute(f'ALTER TABLE market_withdrawals ADD COLUMN {column} {definition}')
    await con.execute("""CREATE TABLE IF NOT EXISTS app_withdrawal_blocks (
        user_id INTEGER PRIMARY KEY, reason TEXT NOT NULL DEFAULT '', blocked INTEGER NOT NULL DEFAULT 1,
        updated_at REAL NOT NULL, updated_by INTEGER NOT NULL DEFAULT 0
    )""")


async def find_market_offers(hash_name: str, api_key: str = ''):
    """Получает реальные лоты с ID, пригодными для buy-for.

    Для покупки нужен search-item-by-hash-name-specific, так как агрегированный
    поиск не гарантирует ID каждого конкретного лота.
    """
    cache_key = (hashlib.sha256((api_key or 'default').encode()).hexdigest()[:12], normalize_item_name(hash_name))
    cached = _market_offer_cache.get(cache_key)
    if cached and time.monotonic() - cached[0] < MARKET_OFFER_CACHE_TTL:
        _market_offer_cache.move_to_end(cache_key)
        return list(cached[1])
    if cached:
        _market_offer_cache.pop(cache_key, None)
    data = await market_request(
        'search-item-by-hash-name-specific',
        {'hash_name': hash_name, 'with_alfaskins': 1}, api_key=api_key
    )
    if data.get('success') is not True:
        print(
            f'[Market.CSGO] specific search rejected: '
            f'name={hash_name!r}, success={data.get("success")!r}, '
            f'error={str(data.get("error") or data.get("message") or "")[:180]}'
        )
        return []

    raw = data.get('data')
    candidates = []
    if isinstance(raw, list):
        candidates = [x for x in raw if isinstance(x, dict)]
    elif isinstance(raw, dict):
        # Некоторые ответы API могут оборачивать список лотов по имени.
        for value in raw.values():
            if isinstance(value, list):
                candidates.extend(x for x in value if isinstance(x, dict))
            elif isinstance(value, dict):
                candidates.append(value)

    offers = []
    wanted = normalize_item_name(hash_name)
    for offer in candidates:
        item_name = str(offer.get('market_hash_name') or hash_name).strip()
        if normalize_item_name(item_name) != wanted:
            continue
        item_id = offer.get('id') or offer.get('item_id')
        if item_id is None:
            continue
        try:
            price = int(Decimal(str(offer.get('price', 0))))
        except Exception:
            continue
        if price <= 0:
            continue
        offers.append({
            'price': price,
            'id': str(item_id),
            'source': str(offer.get('source') or 'STEAM'),
            'hash_name': item_name
        })

    offers.sort(key=lambda x: x['price'])
    print(
        f'[Market.CSGO] specific search parsed: hash={hash_name!r}, '
        f'currency={data.get("currency", "unknown")}, '
        f'raw_type={type(raw).__name__}, raw_count={len(candidates)}, '
        f'valid_offers={len(offers)}'
    )
    _market_offer_cache[cache_key] = (time.monotonic(), list(offers))
    _market_offer_cache.move_to_end(cache_key)
    while len(_market_offer_cache) > _MARKET_OFFER_CACHE_LIMIT:
        _market_offer_cache.popitem(last=False)
    return offers


async def choose_market_withdraw_offer(original_hash: str, budget_cents: int, api_key: str = ''):
    """Find the exact skin first, then progressively widen substitute price bands.

    The stored upgrade catalogue is only a candidate-name source. Every candidate
    is checked against live MarketCSGO offers before it can be purchased.
    """
    exact = await find_market_offers(original_hash, api_key=api_key)
    exact = [x for x in exact if 0 < x['price'] <= budget_cents]
    if exact:
        return min(exact, key=lambda x: x['price']), False

    # Try the closest price band first. If it has no live offers, widen the
    # search gradually while never exceeding the user's original item value.
    bands = (0.90, 0.80, 0.70)
    checked_names = set()
    semaphore = asyncio.Semaphore(3)

    async def lookup_candidate(name):
        async with semaphore:
            try:
                return await find_market_offers(name, api_key=api_key)
            except Exception as exc:
                print(f'[Market.CSGO] substitute lookup failed for {name}: {type(exc).__name__}: {exc}')
                return []

    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        for floor_ratio in bands:
            low = max(1, int(budget_cents * floor_ratio))
            cur = await con.execute(
                """SELECT market_hash_name FROM upgrade_catalog
                   WHERE market_hash_name != ? AND market_hash_name NOT LIKE 'DOTA2::%'
                     AND price_cents BETWEEN ? AND ?
                   ORDER BY ABS(price_cents - ?) ASC LIMIT 120""",
                (original_hash, low, budget_cents, budget_cents)
            )
            names = [r[0] for r in await cur.fetchall() if r[0] not in checked_names]
            checked_names.update(names)
            names = names[:12]
            if not names:
                continue
            batches = await asyncio.gather(*(lookup_candidate(name) for name in names))
            available = []
            for offers in batches:
                for offer in offers:
                    if low <= offer['price'] <= budget_cents:
                        available.append(offer)
            if available:
                selected = max(available, key=lambda x: x['price'])
                return selected, True

    return None, False


async def refresh_market_withdrawal(con, row):
    custom_id, item_id, user_id, hash_name, status, api_key_slot = (*row, 0)[:6]
    if status not in ('processing', 'pending'):
        return status
    try:
        info = await market_request('get-buy-info-by-custom-id', {'custom_id': custom_id}, api_key=market_key_for_slot(api_key_slot))
    except Exception:
        return status
    # Market.CSGO обычно возвращает поля покупки внутри объекта data.
    # Раньше stage читался только из корня ответа, поэтому stage=2/5
    # оставался незамеченным и предмет навсегда зависал в статусе отправки.
    def find_market_stage(value, depth=0):
        if depth > 5:
            return None
        if isinstance(value, dict):
            if value.get('stage') is not None:
                return value.get('stage')
            for key in ('data', 'result', 'buy', 'purchase', 'response', 'info'):
                if key in value:
                    found = find_market_stage(value[key], depth + 1)
                    if found is not None:
                        return found
        elif isinstance(value, list):
            for entry in value[:10]:
                found = find_market_stage(entry, depth + 1)
                if found is not None:
                    return found
        return None

    stage = find_market_stage(info)
    now = time.time()
    if str(stage) == '2':
        # Market.CSGO stage=2 means the withdrawal operation completed successfully.
        # Keep the item in the UI for a short moment as "Обмен принят", then
        # the inventory endpoint will hide it permanently.
        new_status = 'accepted'
        await con.execute(
            "UPDATE user_inventory SET status='trade_accepted' "
            "WHERE id=? AND user_id=? AND status='withdraw_processing'",
            (item_id, user_id)
        )
    elif str(stage) == '5':
        new_status = 'failed'
        await con.execute("UPDATE user_inventory SET status='available' WHERE id=? AND user_id=? AND status='withdraw_processing'", (item_id, user_id))
    else:
        new_status = 'pending'
    await con.execute('UPDATE market_withdrawals SET status=?,market_response=?,updated_at=? WHERE custom_id=?', (new_status, json.dumps(info, ensure_ascii=False), now, custom_id))
    return new_status


async def assess_withdrawal_risk(con, user_id: int, trade_url: str):
    linked=set(); reasons=[]; now=time.time()
    cur=await con.execute('SELECT device_hash FROM app_device_sessions WHERE user_id=? ORDER BY last_seen_at DESC LIMIT 1',(user_id,))
    device=await cur.fetchone()
    if device and device[0]:
        cur=await con.execute('SELECT DISTINCT user_id FROM app_device_sessions WHERE device_hash=? AND last_seen_at>=? AND user_id<>?',(device[0],now-30*86400,user_id))
        ids={int(x[0]) for x in await cur.fetchall()}
        if ids: linked.update(ids); reasons.append('Совпадает идентификатор устройства')
    if trade_url:
        cur=await con.execute('SELECT user_id FROM user_settings WHERE steam_trade_url=? AND user_id<>?',(trade_url,user_id))
        ids={int(x[0]) for x in await cur.fetchall()}
        if ids: linked.update(ids); reasons.append('Одинаковая Steam Trade URL у нескольких аккаунтов')
    cur=await con.execute('SELECT COUNT(*) FROM market_withdrawals WHERE user_id=? AND created_at>=?',(user_id,now-60))
    if int((await cur.fetchone())[0] or 0): reasons.append('Повторные заявки на вывод за короткий интервал')
    cur=await con.execute("SELECT matched_accounts_json FROM app_security_flags WHERE user_id=? AND status='review'",(user_id,))
    for row in await cur.fetchall():
        try: linked.update(int(x) for x in json.loads(row[0] or '[]') if int(x)!=user_id)
        except Exception: pass
    cur=await con.execute('SELECT status FROM app_account_security WHERE user_id=?',(user_id,))
    status=await cur.fetchone()
    if status and status[0]=='review': reasons.append('Аккаунт уже находится на антифрод-проверке')
    return sorted(linked),reasons

@app.post('/api/withdraw')
async def withdraw(payload: dict, user=Depends(authorized_user)):
    uid = int(user['id']); item_id = int(payload.get('item_id', 0)); now_ts = time.time()
    if not market_api_keys():
        raise HTTPException(503, 'Автоматический вывод пока не настроен. Сообщи администратору.')
    api_key_slot = await choose_market_key_slot()
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        await con.execute('BEGIN IMMEDIATE')
        await ensure_market_withdrawals_schema(con)
        # Лимит считаем по реально запущенным операциям за скользящие 24 часа.
        # Подтверждённые отказы (failed) не расходуют попытку; pending/processing/sent расходуют.
        cur = await con.execute("SELECT COUNT(*), MIN(created_at) FROM market_withdrawals WHERE user_id=? AND created_at>=? AND status IN ('processing','pending','sent','review')", (uid, now_ts-WITHDRAW_COOLDOWN_SECONDS))
        daily_count, oldest_active = await cur.fetchone()
        if int(daily_count or 0) >= WITHDRAW_DAILY_LIMIT:
            remain = max(0, int(WITHDRAW_COOLDOWN_SECONDS - (now_ts - float(oldest_active or now_ts))))
            await con.rollback(); hours, rem = divmod(remain, 3600)
            raise HTTPException(429, f'Достигнут лимит: {WITHDRAW_DAILY_LIMIT} предмета за 24 часа. Следующий вывод будет доступен через {hours} ч. {rem//60} мин.')
        cur = await con.execute('SELECT steam_trade_url FROM user_settings WHERE user_id=?', (uid,)); setting = await cur.fetchone()
        if not setting or not setting[0]:
            await con.rollback(); raise HTTPException(400, 'Сначала сохрани Steam Trade URL в инвентаре.')
        trade_url=str(setting[0]); partner,token=parse_steam_trade_url(trade_url)
        cur=await con.execute('SELECT blocked FROM app_withdrawal_blocks WHERE user_id=?',(uid,)); blocked=await cur.fetchone()
        if blocked and int(blocked[0] or 0):
            await con.rollback(); raise HTTPException(403,'Выводы этого аккаунта временно заблокированы администратором.')
        cur = await con.execute('SELECT item_name,status,value_cents FROM user_inventory WHERE id=? AND user_id=?', (item_id, uid)); item = await cur.fetchone()
        if not item or item[1] != 'available':
            await con.rollback(); raise HTTPException(404, 'Предмет недоступен для вывода.')
        if int(item[2] or 0) < WITHDRAW_MIN_VALUE_CENTS:
            await con.rollback(); raise HTTPException(400, 'Минимальная стоимость предмета для вывода — 30 🌑.')
        linked_ids,risk_reasons=await assess_withdrawal_risk(con,uid,trade_url)
        needs_review=bool(linked_ids or risk_reasons)
        custom_id='jakoni_'+secrets.token_hex(16)
        inventory_status='withdraw_review' if needs_review else 'withdraw_processing'
        market_status='review' if needs_review else 'processing'
        cur=await con.execute("UPDATE user_inventory SET status=? WHERE id=? AND user_id=? AND status='available'",(inventory_status,item_id,uid))
        if cur.rowcount!=1:
            await con.rollback(); raise HTTPException(409,'Предмет уже обрабатывается.')
        await con.execute("""INSERT INTO market_withdrawals(custom_id,item_id,user_id,hash_name,status,created_at,updated_at,api_key_slot,review_reason,matched_accounts_json)
            VALUES(?,?,?,?,?,?,?,?,?,?)""",(custom_id,item_id,uid,item[0],market_status,now_ts,now_ts,api_key_slot,'; '.join(risk_reasons),json.dumps(linked_ids)))
        await con.execute('INSERT INTO withdraw_limits(user_id,last_requested_at) VALUES(?,?) ON CONFLICT(user_id) DO UPDATE SET last_requested_at=excluded.last_requested_at',(uid,now_ts))
        if needs_review:
            await ensure_admin_audit_schema(con)
            await con.execute('INSERT INTO app_admin_audit(admin_id,action,target_user_id,details,created_at) VALUES(?,?,?,?,?)',(0,'withdrawal_flagged',uid,f'item={item[0]}; linked_accounts={json.dumps(linked_ids)}; reasons={"; ".join(risk_reasons)}',now_ts))
        await con.commit()

    if needs_review:
        return {'ok':True,'status':'review','message':'Заявка на вывод отправлена на дополнительную проверку. Предмет временно зарезервирован в инвентаре.'}

    try:
        async with _market_withdraw_semaphore:
            return await _process_market_withdrawal(
                uid, item_id, item, custom_id, partner, token, api_key_slot
            )
    except HTTPException:
        raise


async def _process_market_withdrawal(uid, item_id, item, custom_id, partner, token, api_key_slot=0):
    # Проверяем баланс и доступные предложения до покупки. Цена из инвентаря не считается рыночной ценой.
    try:
        api_key = market_key_for_slot(api_key_slot)
        balance = await market_request('get-money', {}, api_key=api_key)
        keys = market_api_keys()
        if (balance.get('success') is not True or str(balance.get('currency','')).upper() != 'RUB') and len(keys) > 1:
            alternate_slot = 1 - int(api_key_slot)
            alternate_key = market_key_for_slot(alternate_slot)
            alternate_balance = await market_request('get-money', {}, api_key=alternate_key)
            if (alternate_balance.get('success') is True
                    and str(alternate_balance.get('currency', '')).upper() == 'RUB'):
                api_key_slot, api_key, balance = alternate_slot, alternate_key, alternate_balance
                async with aiosqlite.connect(DB_PATH, timeout=30) as con:
                    await con.execute(
                        'UPDATE market_withdrawals SET api_key_slot=?,updated_at=? WHERE custom_id=?',
                        (api_key_slot, time.time(), custom_id)
                    )
                    await con.commit()
        if balance.get('success') is not True or str(balance.get('currency','')).upper() != 'RUB':
            raise HTTPException(503, 'Не удалось подтвердить RUB-баланс MarketCSGO по настроенным ключам. Покупка не запускалась.')
        selected, substituted = await choose_market_withdraw_offer(item[0], int(item[2] or 0), api_key=api_key)
        if not selected:
            raise HTTPException(404, f'На MarketCSGO нет исходного скина или подходящей замены в пределах {int(item[2] or 0)/100:.2f} 🌑. Предмет остался в инвентаре.')
        price = selected['price']
        # If the round-robin key has insufficient funds, try the other
        # configured key before failing the user's withdrawal.
        keys = market_api_keys()
        if float(balance.get('money', 0)) * 100 < price and len(keys) > 1:
            alternate_slot = 1 - int(api_key_slot)
            alternate_key = market_key_for_slot(alternate_slot)
            alternate_balance = await market_request('get-money', {}, api_key=alternate_key)
            if (alternate_balance.get('success') is True
                    and str(alternate_balance.get('currency', '')).upper() == 'RUB'
                    and float(alternate_balance.get('money', 0)) * 100 >= price):
                api_key_slot = alternate_slot
                api_key = alternate_key
                balance = alternate_balance
                async with aiosqlite.connect(DB_PATH, timeout=30) as con:
                    await con.execute(
                        'UPDATE market_withdrawals SET api_key_slot=?,updated_at=? WHERE custom_id=?',
                        (api_key_slot, time.time(), custom_id)
                    )
                    await con.commit()
        market_item_id = selected['id']
        source = selected['source']
        delivered_hash_name = selected['hash_name']
        if float(balance.get('money', 0)) * 100 < price:
            raise HTTPException(400, 'На балансе MarketCSGO недостаточно средств для покупки этого предмета.')
        result = await market_request('buy-for', {'id':market_item_id, 'price':price, 'partner':partner, 'token':token, 'custom_id':custom_id, 'buy_alfaskin': 1 if source.upper() == 'ALFASKIN' else 0}, api_key=api_key)
        if result.get('success') is not True:
            # Не считаем отказ окончательным, пока не проверим custom_id: запрос мог пройти на стороне маркета.
            check = await market_request('get-buy-info-by-custom-id', {'custom_id':custom_id}, api_key=api_key)
            if check.get('success') is not True and not check.get('stage'):
                async with aiosqlite.connect(DB_PATH, timeout=30) as con:
                    await con.execute("UPDATE user_inventory SET status='available' WHERE id=? AND user_id=? AND status='withdraw_processing'", (item_id,uid))
                    await con.execute("UPDATE market_withdrawals SET status='failed',market_response=?,updated_at=? WHERE custom_id=?", (json.dumps({'buy':result,'check':check},ensure_ascii=False),time.time(),custom_id)); await con.commit()
                raise HTTPException(502, 'MarketCSGO отклонил покупку. Предмет возвращён в инвентарь.')
            result = check
        async with aiosqlite.connect(DB_PATH, timeout=30) as con:
            await ensure_market_withdrawals_schema(con)
            await con.execute('UPDATE market_withdrawals SET market_item_id=?,price=?,status=?,market_response=?,updated_at=?,delivered_hash_name=? WHERE custom_id=?', (market_item_id,price,'pending',json.dumps(result,ensure_ascii=False),time.time(),delivered_hash_name,custom_id)); await con.commit()
        message = 'Покупка оформлена. MarketCSGO отправляет предмет в Steam. Статус обновится автоматически; не создавай повторную заявку.'
        if substituted:
            message = f'Исходного скина нет в наличии. Автоматически подобрана замена «{delivered_hash_name}» стоимостью {price/100:.2f} 🌑. Предмет отправляется в Steam.'
        return {'ok':True,'status':'pending','substituted':substituted,'delivered_name':delivered_hash_name,'message':message}
    except HTTPException as exc:
        # Для понятного отказа до фактической покупки возвращаем предмет; неоднозначные сетевые сбои оставляем на проверку.
        if exc.status_code in (400,404,503):
            async with aiosqlite.connect(DB_PATH, timeout=30) as con:
                await con.execute("UPDATE user_inventory SET status='available' WHERE id=? AND user_id=? AND status='withdraw_processing'", (item_id,uid))
                await con.execute("UPDATE market_withdrawals SET status='failed',market_response=?,updated_at=? WHERE custom_id=?", (json.dumps({'error':str(exc.detail)},ensure_ascii=False),time.time(),custom_id)); await con.commit()
        raise
    except Exception as exc:
        print(f'[Market.CSGO] withdrawal uncertain: {type(exc).__name__}')
        async with aiosqlite.connect(DB_PATH, timeout=30) as con:
            await con.execute("UPDATE market_withdrawals SET status='pending',market_response=?,updated_at=? WHERE custom_id=?", (json.dumps({'error':'uncertain_network_result'},ensure_ascii=False),time.time(),custom_id)); await con.commit()
        return {'ok':True,'status':'pending','message':'Запрос отправлен, подтверждаем результат у MarketCSGO. Не нажимай вывод повторно; статус появится после проверки.'}


@app.get('/api/withdraw/status')
async def user_withdraw_status(item_id: int = 0, user=Depends(authorized_user)):
    uid = int(user['id'])
    results = []
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        await ensure_market_withdrawals_schema(con)
        if item_id > 0:
            cur = await con.execute(
                "SELECT custom_id,item_id,user_id,hash_name,status,api_key_slot,updated_at "
                "FROM market_withdrawals WHERE user_id=? AND item_id=? ORDER BY id DESC LIMIT 1",
                (uid, int(item_id))
            )
        else:
            cur = await con.execute(
                "SELECT custom_id,item_id,user_id,hash_name,status,api_key_slot,updated_at "
                "FROM market_withdrawals WHERE user_id=? ORDER BY id DESC LIMIT 5",
                (uid,)
            )
        rows = await cur.fetchall()
        now = time.time()
        for row in rows:
            state = row[4]
            # Do not hammer MarketCSGO every 5 seconds from every browser.
            # A status refresh is allowed at most once per 10 seconds per order.
            if state in ('processing', 'pending') and now - float(row[6] or 0) >= 10:
                state = await refresh_market_withdrawal(con, row[:6])
            results.append({'item_id': row[1], 'name': row[3], 'status': state})
        await con.commit()
    return {'items': results}

# =========================================================
# TASKS, REFERRAL RACE AND ADMIN
# =========================================================
ADMIN_IDS = {1001346082, 5281303052}
ADMIN_ID = 5281303052


def require_admin(user):
    if int(user.get('id', 0)) not in ADMIN_IDS:
        raise HTTPException(403, 'Доступ только для администратора')


@app.post('/api/device/check')
async def register_device_signal(payload: dict, user=Depends(authorized_user)):
    """Сигнал совпадения браузерного токена. Это повод для проверки, не доказательство мультиаккаунта."""
    uid = int(user['id'])
    raw_device = str(payload.get('device_id') or '').strip()
    if not re.fullmatch(r'[A-Za-z0-9._:-]{20,100}', raw_device):
        raise HTTPException(400, 'Некорректный идентификатор устройства')
    # Сохраняем только хеш, исходный идентификатор не попадает в базу.
    device_hash = hashlib.sha256((BOT_TOKEN + ':' + raw_device).encode()).hexdigest()
    now = time.time()
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        cur = await con.execute('SELECT user_id FROM app_device_sessions WHERE device_hash=? AND last_seen_at>=? AND user_id<>?',
                                 (device_hash, now - 30*86400, uid))
        matches = [int(row[0]) for row in await cur.fetchall()]
        await con.execute('''INSERT INTO app_device_sessions(device_hash,user_id,first_seen_at,last_seen_at)
            VALUES(?,?,?,?) ON CONFLICT(device_hash,user_id) DO UPDATE SET last_seen_at=excluded.last_seen_at''',
            (device_hash, uid, now, now))
        if matches:
            all_ids = sorted(set(matches + [uid]))
            for account_id in all_ids:
                other_ids = [x for x in all_ids if x != account_id]
                await con.execute('''INSERT INTO app_security_flags(user_id,device_hash,matched_accounts_json,status,created_at,updated_at)
                    VALUES(?,?,?,'review',?,?) ON CONFLICT(user_id,device_hash) DO UPDATE SET
                    matched_accounts_json=excluded.matched_accounts_json,
                    status=CASE WHEN app_security_flags.status='cleared' THEN 'review' ELSE app_security_flags.status END,
                    updated_at=excluded.updated_at''',
                    (account_id, device_hash, json.dumps(other_ids), now, now))
                await con.execute('''INSERT INTO app_account_security(user_id,status,reason,updated_at,updated_by)
                    VALUES(?,'review','Совпадение локального идентификатора браузера с другим Telegram-аккаунтом',?,0)
                    ON CONFLICT(user_id) DO NOTHING''', (account_id, now))
        await con.commit()
    return {'ok': True, 'review_required': bool(matches)}


@app.get('/api/admin/security/reviews')
async def admin_security_reviews(limit: int = 10, offset: int = 0, user=Depends(authorized_user)):
    require_admin(user)
    # Clamp paging inputs so malformed/large requests cannot break the admin view.
    limit = max(1, min(int(limit or 10), 10))
    offset = max(0, int(offset or 0))
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        con.row_factory = aiosqlite.Row
        cur = await con.execute("SELECT COUNT(*) FROM app_security_flags WHERE status='review'")
        total = int((await cur.fetchone())[0] or 0)
        cur = await con.execute('''SELECT f.id,f.user_id,f.matched_accounts_json,f.status,f.created_at,
            COALESCE(p.display_name,'Игрок') AS display_name,COALESCE(p.username,'') AS username,
            COALESCE(s.status,'review') AS account_status
            FROM app_security_flags f
            LEFT JOIN app_user_profiles p ON p.user_id=f.user_id
            LEFT JOIN app_account_security s ON s.user_id=f.user_id
            WHERE f.status='review' ORDER BY f.created_at DESC, f.id DESC LIMIT ? OFFSET ?''', (limit, offset))
        rows = [dict(row) for row in await cur.fetchall()]
    out=[]
    for row in rows:
        try: row['matched_accounts'] = json.loads(row.pop('matched_accounts_json') or '[]')
        except Exception: row['matched_accounts'] = []
        out.append(row)
    return {'reviews': out, 'total': total, 'limit': limit, 'offset': offset,
            'has_more': offset + len(out) < total}


@app.post('/api/admin/security/{user_id}/decision')
async def admin_security_decision(user_id:int,payload:dict,user=Depends(authorized_user)):
    require_admin(user)
    decision=str(payload.get('decision') or '').strip().lower()
    reason=str(payload.get('reason') or '').strip()[:300]
    if decision not in ('clear','block','review'):
        raise HTTPException(400,'Неизвестное решение')
    status={'clear':'cleared','block':'blocked','review':'review'}[decision]
    now=time.time()
    if user_id in ADMIN_IDS and decision=='block':
        raise HTTPException(400,'Нельзя заблокировать аккаунт администратора')
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        await con.execute('''INSERT INTO app_account_security(user_id,status,reason,updated_at,updated_by)
            VALUES(?,?,?,?,?) ON CONFLICT(user_id) DO UPDATE SET status=excluded.status,reason=excluded.reason,
            updated_at=excluded.updated_at,updated_by=excluded.updated_by''',
            (user_id,status,reason or ('Доступ ограничен администратором' if decision=='block' else ''),now,int(user['id'])))
        await con.execute("UPDATE app_security_flags SET status=?,updated_at=? WHERE user_id=? AND status='review'",
                          (status,now,user_id))
        await ensure_admin_audit_schema(con)
        await con.execute('INSERT INTO app_admin_audit(admin_id,action,target_user_id,details,created_at) VALUES(?,?,?,?,?)',
                          (int(user['id']),f'account_{decision}',user_id,reason,now))
        await con.commit()
    return {'ok':True,'status':status}




async def ensure_admin_audit_schema(con):
    await con.execute("""CREATE TABLE IF NOT EXISTS app_admin_audit (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        admin_id INTEGER NOT NULL,
        action TEXT NOT NULL,
        target_user_id INTEGER NOT NULL DEFAULT 0,
        details TEXT NOT NULL DEFAULT '',
        created_at REAL NOT NULL
    )""")


@app.get('/api/admin/finance')
async def admin_finance_analytics(limit: int = 6, offset: int = 0, user=Depends(authorized_user)):
    """Финансовая сводка по фактическим проводкам ledger и заявкам на вывод."""
    require_admin(user)
    limit = max(1, min(int(limit or 6), 6))
    offset = max(0, int(offset or 0))
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        con.row_factory = aiosqlite.Row
        cur = await con.execute("""SELECT
            COALESCE(SUM(CASE WHEN amount_cents>0 THEN amount_cents ELSE 0 END),0) credits,
            COALESCE(SUM(CASE WHEN amount_cents<0 THEN -amount_cents ELSE 0 END),0) debits,
            COUNT(*) operations FROM ledger""")
        totals = dict(await cur.fetchone())
        cur = await con.execute('SELECT COUNT(*) FROM ledger')
        recent_total = int((await cur.fetchone())[0] or 0)
        cur = await con.execute("""SELECT reason,amount_cents,created_at,user_id FROM ledger
            ORDER BY id DESC LIMIT ? OFFSET ?""", (limit, offset))
        recent = [dict(r) for r in await cur.fetchall()]
        cur = await con.execute("""SELECT status,COUNT(*) count,COALESCE(SUM(price),0) amount
            FROM market_withdrawals GROUP BY status""")
        withdrawals = [dict(r) for r in await cur.fetchall()]
        cur = await con.execute("""SELECT event_type,COUNT(*) count,COALESCE(SUM(amount_cents),0) amount
            FROM economy_events GROUP BY event_type ORDER BY count DESC LIMIT 12""")
        events = [dict(r) for r in await cur.fetchall()]
    return {'credits_cents':int(totals['credits'] or 0),'debits_cents':int(totals['debits'] or 0),
            'net_cents':int(totals['credits'] or 0)-int(totals['debits'] or 0),
            'operations':int(totals['operations'] or 0),'withdrawals':withdrawals,
            'events':events,'recent':recent,'recent_total':recent_total,'recent_limit':limit,'recent_offset':offset,'recent_has_more':offset+len(recent)<recent_total}


@app.get('/api/admin/audit')
async def admin_audit_log(limit:int=60,user=Depends(authorized_user)):
    require_admin(user)
    limit=max(1,min(int(limit or 60),150))
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        con.row_factory=aiosqlite.Row
        await ensure_admin_audit_schema(con)
        cur=await con.execute("""SELECT a.*,COALESCE(p.display_name,'') admin_name
            FROM app_admin_audit a LEFT JOIN app_user_profiles p ON p.user_id=a.admin_id
            ORDER BY a.id DESC LIMIT ?""",(limit,))
        rows=[dict(r) for r in await cur.fetchall()]
    return {'items':rows}


@app.post('/api/admin/users/{user_id}/balance')
async def admin_adjust_user_balance(user_id:int,payload:dict,user=Depends(authorized_user)):
    """Безопасная ручная корректировка баланса: сумма в 🌑, обязательная причина."""
    require_admin(user)
    direction=str(payload.get('direction') or '').strip().lower()
    reason=str(payload.get('reason') or '').strip()[:300]
    raw_amount=payload.get('amount')
    if direction not in ('add','subtract'):
        raise HTTPException(400,'Выбери начисление или списание')
    if not reason:
        raise HTTPException(400,'Укажи причину операции')
    try:
        amount_float=float(raw_amount)
        if not (amount_float > 0 and amount_float < 100000000):
            raise ValueError()
        amount_cents=int(round(amount_float*100))
    except (TypeError,ValueError,OverflowError):
        raise HTTPException(400,'Укажи корректную сумму больше нуля')
    if amount_cents <= 0:
        raise HTTPException(400,'Сумма слишком мала')
    delta=amount_cents if direction=='add' else -amount_cents
    now=time.time()
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        await con.execute('BEGIN IMMEDIATE')
        cur=await con.execute('SELECT balance_cents FROM users WHERE user_id=?',(user_id,))
        row=await cur.fetchone()
        if not row:
            await con.rollback()
            raise HTTPException(404,'Пользователь не найден')
        if direction=='subtract' and int(row[0] or 0)<amount_cents:
            await con.rollback()
            raise HTTPException(400,'Недостаточно средств на балансе пользователя')
        cur=await con.execute('UPDATE users SET balance_cents=balance_cents+? WHERE user_id=? AND (? >= 0 OR balance_cents>=?)',
                              (delta,user_id,delta,amount_cents if direction=='subtract' else 0))
        if cur.rowcount != 1:
            await con.rollback()
            raise HTTPException(409,'Баланс изменился. Обнови профиль и повтори')
        signed_reason=('Ручное начисление администратором: ' if direction=='add' else 'Ручное списание администратором: ')+reason
        await con.execute('INSERT INTO ledger(user_id,amount_cents,reason) VALUES(?,?,?)',(user_id,delta,signed_reason))
        await ensure_admin_audit_schema(con)
        await con.execute('INSERT INTO app_admin_audit(admin_id,action,target_user_id,details,created_at) VALUES(?,?,?,?,?)',
                          (int(user['id']),'balance_'+direction,user_id,f'{amount_cents} cents · {reason}',now))
        cur=await con.execute('SELECT balance_cents FROM users WHERE user_id=?',(user_id,))
        new_balance=int((await cur.fetchone())[0] or 0)
        await con.commit()
    return {'ok':True,'user_id':user_id,'balance_cents':new_balance,'changed_cents':delta}


@app.get('/api/admin/users/{user_id}/inventory')
async def admin_user_inventory(user_id:int,user=Depends(authorized_user)):
    require_admin(user)
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        con.row_factory=aiosqlite.Row
        cur=await con.execute("""SELECT id,item_name,item_image,value_cents,status,source
            FROM user_inventory WHERE user_id=? ORDER BY id DESC LIMIT 100""",(user_id,))
        rows=[dict(r) for r in await cur.fetchall()]
        cur=await con.execute("SELECT 1 FROM users WHERE user_id=?",(user_id,))
        if not await cur.fetchone(): raise HTTPException(404,'Пользователь не найден')
    return {'items':rows}


@app.post('/api/admin/users/{user_id}/inventory/grant')
async def admin_grant_inventory_item(user_id:int,payload:dict,user=Depends(authorized_user)):
    require_admin(user)
    name=str(payload.get('name') or '').strip()[:180]
    image=str(payload.get('image') or '').strip()[:1000]
    reason=str(payload.get('reason') or '').strip()[:300]
    try: value=int(round(float(payload.get('value') or 0)*100))
    except (TypeError,ValueError,OverflowError): value=0
    if not name or not reason: raise HTTPException(400,'Укажи название предмета и причину выдачи')
    if value<=0 or value>10000000000: raise HTTPException(400,'Укажи корректную стоимость предмета')
    if image and not (image.startswith('https://') or image.startswith('http://') or image.startswith('/')):
        raise HTTPException(400,'Некорректная ссылка на изображение')
    now=time.time()
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        await con.execute('BEGIN IMMEDIATE')
        cur=await con.execute('SELECT 1 FROM users WHERE user_id=?',(user_id,))
        if not await cur.fetchone():
            await con.rollback(); raise HTTPException(404,'Пользователь не найден')
        cur=await con.execute("""INSERT INTO user_inventory(user_id,item_name,item_image,value_cents,status,source)
            VALUES(?,?,?,?, 'available','admin_grant')""",(user_id,name,image,value))
        item_id=int(cur.lastrowid)
        await ensure_admin_audit_schema(con)
        await con.execute('INSERT INTO app_admin_audit(admin_id,action,target_user_id,details,created_at) VALUES(?,?,?,?,?)',
            (int(user['id']),'inventory_grant',user_id,f'item_id={item_id}; {name}; {value} cents; {reason}',now))
        await con.commit()
    return {'ok':True,'item_id':item_id}


@app.post('/api/admin/users/{user_id}/inventory/{item_id}/remove')
async def admin_remove_inventory_item(user_id:int,item_id:int,payload:dict,user=Depends(authorized_user)):
    require_admin(user)
    reason=str(payload.get('reason') or '').strip()[:300]
    if not reason: raise HTTPException(400,'Укажи причину удаления предмета')
    now=time.time()
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        await con.execute('BEGIN IMMEDIATE')
        cur=await con.execute("""SELECT item_name,value_cents,status FROM user_inventory
            WHERE id=? AND user_id=?""",(item_id,user_id))
        row=await cur.fetchone()
        if not row:
            await con.rollback(); raise HTTPException(404,'Предмет не найден')
        if str(row[2])!='available':
            await con.rollback(); raise HTTPException(409,'Можно удалить только доступный предмет')
        cur=await con.execute("UPDATE user_inventory SET status='admin_removed' WHERE id=? AND user_id=? AND status='available'",(item_id,user_id))
        if cur.rowcount!=1:
            await con.rollback(); raise HTTPException(409,'Предмет уже изменился. Обнови список')
        await ensure_admin_audit_schema(con)
        await con.execute('INSERT INTO app_admin_audit(admin_id,action,target_user_id,details,created_at) VALUES(?,?,?,?,?)',
            (int(user['id']),'inventory_remove',user_id,f'item_id={item_id}; {row[0]}; {int(row[1] or 0)} cents; {reason}',now))
        await con.commit()
    return {'ok':True}


@app.get('/api/admin/analytics')
async def admin_analytics(user=Depends(authorized_user)):
    'Ключевые метрики проекта. Все суммы хранятся в копейках/центах баланса.'
    require_admin(user)
    now = time.time()
    today = time.strftime('%Y-%m-%d', time.gmtime())
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        async def scalar(sql, args=()):
            cur = await con.execute(sql, args)
            row = await cur.fetchone()
            return int(row[0] or 0) if row else 0
        total_users = await scalar('SELECT COUNT(*) FROM users')
        active_users = await scalar('SELECT COUNT(*) FROM users WHERE is_active=1')
        new_today = await scalar("SELECT COUNT(*) FROM users WHERE date(created_at)=date(?)", (today,))
        new_week = await scalar("SELECT COUNT(*) FROM users WHERE datetime(created_at)>=datetime('now','-7 days')")
        online_24h = await scalar('SELECT COUNT(*) FROM app_user_profiles WHERE last_seen_at>=?', (now-86400,))
        online_7d = await scalar('SELECT COUNT(*) FROM app_user_profiles WHERE last_seen_at>=?', (now-7*86400,))
        balance = await scalar('SELECT COALESCE(SUM(balance_cents),0) FROM users')
        earned = await scalar('SELECT COALESCE(SUM(total_earned_cents),0) FROM users')
        referrals = await scalar('SELECT COUNT(*) FROM users WHERE referrer_id IS NOT NULL AND referrer_id<>0')
        contracts = await scalar("SELECT COUNT(*) FROM game_actions WHERE game='contract'")
        cases = await scalar("SELECT COUNT(*) FROM game_actions WHERE game IN ('case','promo_case')")
        upgrades = await scalar("SELECT COUNT(*) FROM game_actions WHERE game='upgrade'")
        pending_withdrawals = await scalar("SELECT COUNT(*) FROM market_withdrawals WHERE status IN ('processing','pending')")
        suspicious = await scalar("SELECT COUNT(DISTINCT user_id) FROM app_security_flags WHERE status='review'")
    return {'users_total':total_users,'users_active':active_users,'new_today':new_today,'new_week':new_week,
            'active_24h':online_24h,'active_7d':online_7d,'balance_total_cents':balance,
            'earned_total_cents':earned,'referrals_total':referrals,'contracts_total':contracts,
            'cases_total':cases,'upgrades_total':upgrades,'withdrawals_pending':pending_withdrawals,
            'security_review':suspicious}


@app.get('/api/admin/traffic')
async def admin_traffic(task_id: int = 0, category: str = 'all', limit: int = 100, user=Depends(authorized_user)):
    """Traffic report based only on recorded task clicks, claims and security flags."""
    require_admin(user)
    limit = max(1, min(int(limit or 100), 500))
    category = str(category or 'all').lower()
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        con.row_factory = aiosqlite.Row
        await ensure_task_schema(con)
        await con.execute("CREATE TABLE IF NOT EXISTS task_link_clicks (id INTEGER PRIMARY KEY AUTOINCREMENT, task_id INTEGER NOT NULL, user_id INTEGER NOT NULL, clicked_at REAL NOT NULL)")
        tasks_cur = await con.execute("SELECT id,title,active,COALESCE(task_type,'manual') AS task_type FROM app_tasks ORDER BY id DESC")
        tasks = [dict(r) for r in await tasks_cur.fetchall()]
        if task_id and not any(int(t['id']) == int(task_id) for t in tasks):
            raise HTTPException(404, 'Задание не найдено')
        where = 'WHERE c.task_id=?' if task_id else ''
        args = (int(task_id),) if task_id else ()
        clicks_cur = await con.execute(f"SELECT COUNT(*) FROM task_link_clicks {'WHERE task_id=?' if task_id else ''}", args)
        clicks = int((await clicks_cur.fetchone())[0] or 0)
        claims_cur = await con.execute(f"SELECT COUNT(*) FROM task_claims c {where}", args)
        completed = int((await claims_cur.fetchone())[0] or 0)
        pending_cur = await con.execute(f"SELECT COUNT(*) FROM task_submissions s {'WHERE s.task_id=? AND s.status=\'pending\'' if task_id else "WHERE s.status='pending'"}", args)
        pending = int((await pending_cur.fetchone())[0] or 0)
        # Task-specific participants; without task selection show users who completed any task.
        join = 'JOIN task_claims c ON c.user_id=u.user_id AND c.task_id=?' if task_id else 'JOIN task_claims c ON c.user_id=u.user_id'
        qargs = (int(task_id),) if task_id else ()
        cur = await con.execute(f"""SELECT u.user_id, COALESCE(u.username,'') username, COALESCE(u.first_name,'') first_name,
                    COALESCE(u.is_active,1) is_active, COALESCE(u.created_at,'') created_at,
                    COUNT(DISTINCT f.id) flag_count,
                    COALESCE((SELECT COUNT(DISTINCT s2.user_id) FROM app_device_sessions s1 JOIN app_device_sessions s2 ON s1.device_hash=s2.device_hash WHERE s1.user_id=u.user_id AND s2.user_id<>u.user_id),0) twin_count,
                    MIN(c.claimed_at) completed_at
                FROM users u {join}
                LEFT JOIN app_security_flags f ON f.user_id=u.user_id AND f.status='review'
                GROUP BY u.user_id ORDER BY completed_at DESC LIMIT ?""", (*qargs, limit))
        rows = [dict(r) for r in await cur.fetchall()]
        # Derive broad, explainable buckets; no nationality/ethnicity inference.
        for r in rows:
            r['category'] = ('blocked' if not int(r['is_active'] or 0) else 'suspicious' if int(r['flag_count'] or 0) else 'multi' if int(r['twin_count'] or 0) else 'clean')
        counts = {'all': len(rows), 'suspicious': sum(r['category']=='suspicious' for r in rows), 'multi': sum(r['category']=='multi' for r in rows), 'blocked': sum(r['category']=='blocked' for r in rows), 'clean': sum(r['category']=='clean' for r in rows)}
        if category != 'all':
            rows = [r for r in rows if r['category'] == category]
        # Click-through is measurable only from the moment tracking was deployed.
        return {'tasks': tasks, 'selected_task_id': int(task_id or 0), 'clicks': clicks, 'completed': completed,
                'pending': pending, 'counts': counts, 'participants': rows,
                'click_tracking_since': 'после установки этой версии',
                'subscription_status_available': False}


@app.get('/api/admin/users')
async def admin_search_users(q: str = '', limit: int = 10, offset: int = 0, user=Depends(authorized_user)):
    require_admin(user)
    q = str(q or '').strip()[:80]
    limit = max(1, min(int(limit or 10), 10))
    offset = max(0, min(int(offset or 0), 100000000))
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        con.row_factory = aiosqlite.Row
        base = '''SELECT u.user_id,u.username,u.first_name,u.balance_cents,u.total_earned_cents,
                         u.is_active,u.created_at,u.referrer_id,
                         COALESCE(p.display_name,'') AS display_name,
                         COALESCE(p.last_seen_at,0) AS last_seen_at,
                         COALESCE(sec.status,'') AS security_status
                  FROM users u LEFT JOIN app_user_profiles p ON p.user_id=u.user_id
                  LEFT JOIN app_account_security sec ON sec.user_id=u.user_id'''
        where = ''
        args = ()
        if q:
            like = f'%{q}%'
            where = ''' WHERE CAST(u.user_id AS TEXT) LIKE ? OR u.username LIKE ?
                OR u.first_name LIKE ? OR p.display_name LIKE ?'''
            args = (like,like,like,like)
        cur = await con.execute('SELECT COUNT(*) FROM users u LEFT JOIN app_user_profiles p ON p.user_id=u.user_id' + where, args)
        total = int((await cur.fetchone())[0] or 0)
        cur = await con.execute(base + where + ' ORDER BY COALESCE(p.last_seen_at,0) DESC, u.user_id DESC LIMIT ? OFFSET ?', args+(limit,offset))
        rows = [dict(r) for r in await cur.fetchall()]
    return {'users':rows,'total':total,'limit':limit,'offset':offset,'has_more':offset+len(rows)<total}


@app.get('/api/admin/users/{user_id}')
async def admin_user_detail(user_id:int,user=Depends(authorized_user)):
    require_admin(user)
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        await ensure_market_withdrawals_schema(con)
        con.row_factory = aiosqlite.Row
        cur = await con.execute('''SELECT u.user_id,u.username,u.first_name,u.balance_cents,u.total_earned_cents,
            u.is_active,u.created_at,u.referrer_id,COALESCE(p.display_name,'') display_name,
            COALESCE(p.last_seen_at,0) last_seen_at,COALESCE(sec.status,'') security_status,
            COALESCE(sec.reason,'') security_reason,COALESCE(wb.blocked,0) withdrawal_blocked,
            COALESCE(wb.reason,'') withdrawal_block_reason FROM users u
            LEFT JOIN app_user_profiles p ON p.user_id=u.user_id
            LEFT JOIN app_account_security sec ON sec.user_id=u.user_id
            LEFT JOIN app_withdrawal_blocks wb ON wb.user_id=u.user_id WHERE u.user_id=?''',(user_id,))
        row = await cur.fetchone()
        if not row: raise HTTPException(404,'Пользователь не найден')
        cur = await con.execute('SELECT amount_cents,reason,created_at FROM ledger WHERE user_id=? ORDER BY id DESC LIMIT 20',(user_id,))
        history = [dict(r) for r in await cur.fetchall()]
        cur = await con.execute('SELECT game,COUNT(*) AS total FROM game_actions WHERE user_id=? GROUP BY game',(user_id,))
        activity = [dict(r) for r in await cur.fetchall()]
        # Подробная история последних игровых действий для админ-профиля.
        cur = await con.execute('''SELECT id,game,amount,detail,created_at
            FROM game_actions WHERE user_id=? ORDER BY id DESC LIMIT 30''',(user_id,))
        game_history = [dict(r) for r in await cur.fetchall()]
        cur = await con.execute('SELECT COUNT(*) FROM users WHERE referrer_id=?',(user_id,))
        refs = int((await cur.fetchone())[0] or 0)
    return {'user':dict(row),'ledger':history,'activity':activity,'game_history':game_history,'referrals':refs}


@app.post('/api/admin/users/{user_id}/security')
async def admin_set_user_security(user_id:int,payload:dict,user=Depends(authorized_user)):
    require_admin(user)
    action = str(payload.get('action') or '').strip().lower()
    reason = str(payload.get('reason') or '').strip()[:300]
    if action not in ('block','unblock','review'):
        raise HTTPException(400,'Неизвестное действие')
    if user_id in ADMIN_IDS and action == 'block':
        raise HTTPException(400,'Нельзя заблокировать аккаунт администратора')
    status = {'block':'blocked','unblock':'cleared','review':'review'}[action]
    now = time.time()
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        await con.execute('''INSERT INTO app_account_security(user_id,status,reason,updated_at,updated_by)
            VALUES(?,?,?,?,?) ON CONFLICT(user_id) DO UPDATE SET status=excluded.status,reason=excluded.reason,
            updated_at=excluded.updated_at,updated_by=excluded.updated_by''',
            (user_id,status,reason or ('Доступ ограничен администратором' if action=='block' else ''),now,int(user['id'])))
        await ensure_admin_audit_schema(con)
        await con.execute('INSERT INTO app_admin_audit(admin_id,action,target_user_id,details,created_at) VALUES(?,?,?,?,?)',
                          (int(user['id']),f'user_{action}',user_id,reason,now))
        await con.commit()
    return {'ok':True,'status':status}


@app.get('/api/admin/marketcsgo/status')
async def admin_marketcsgo_status(user=Depends(authorized_user)):
    """Проверяет оба настроенных ключа, не возвращая их клиенту."""
    require_admin(user)
    keys = market_api_keys()
    if not keys:
        return {'configured': False, 'connected': False,
                'message': 'Не заданы MARKETCSGO_API_KEY и MARKETCSGO_API_KEY_2 в Railway.'}
    results = []
    timeout = aiohttp.ClientTimeout(total=12, connect=5)
    for index, key in enumerate(keys, start=1):
        try:
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get(
                    'https://market.csgo.com/api/v2/get-money',
                    params={'key': key},
                ) as response:
                    data = await response.json(content_type=None)
                    ok = response.status == 200 and isinstance(data, dict) and data.get('success') is True
                    currency = str(data.get('currency') or 'неизвестно') if isinstance(data, dict) else 'неизвестно'
                    money = data.get('money') if isinstance(data, dict) and ok else None
                    money_settlement = data.get('money_settlement') if isinstance(data, dict) and ok else None
                    results.append({
                        'slot': index,
                        'connected': bool(ok),
                        'currency': currency,
                        'money': money,
                        'money_settlement': money_settlement,
                        'error': (str(data.get('error') or data.get('message') or '')[:180]
                                  if isinstance(data, dict) and not ok else '')
                    })
        except Exception:
            results.append({'slot': index, 'connected': False})
    connected_items = [item for item in results if item['connected']]
    connected = len(connected_items)
    # Keep top-level balance fields for compatibility with older Mini App builds,
    # while the current UI renders the balance of every configured API key.
    primary = connected_items[0] if connected_items else {}
    return {
        'configured': True, 'connected': connected > 0,
        'keys_total': len(keys), 'keys_connected': connected,
        'keys': results,
        'money': primary.get('money'),
        'money_settlement': primary.get('money_settlement'),
        'currency': primary.get('currency', 'неизвестно'),
        'message': f'Подключено ключей Market.CSGO: {connected} из {len(keys)}.'
    }


async def ensure_app_star_promo_schema(con):
    await con.execute("""CREATE TABLE IF NOT EXISTS app_star_promos (
        id INTEGER PRIMARY KEY AUTOINCREMENT, code TEXT NOT NULL UNIQUE,
        reward_cents INTEGER NOT NULL, max_uses INTEGER NOT NULL,
        uses INTEGER NOT NULL DEFAULT 0, active INTEGER NOT NULL DEFAULT 1,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
    await con.execute("""CREATE TABLE IF NOT EXISTS app_star_promo_redemptions (
        promo_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
        amount_cents INTEGER NOT NULL, redeemed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY(promo_id,user_id))""")
    await con.commit()


@app.get('/api/admin/withdrawal-reviews')
async def admin_withdrawal_reviews(user=Depends(authorized_user)):
    require_admin(user)
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        await ensure_market_withdrawals_schema(con)
        cur=await con.execute("""SELECT w.id,w.custom_id,w.item_id,w.user_id,w.hash_name,w.review_reason,w.matched_accounts_json,w.created_at,
            COALESCE(NULLIF(p.display_name,''),NULLIF(u.first_name,''),'Игрок'),COALESCE(u.username,''),COALESCE(i.item_image,''),COALESCE(i.value_cents,0)
            FROM market_withdrawals w LEFT JOIN users u ON u.user_id=w.user_id
            LEFT JOIN app_user_profiles p ON p.user_id=w.user_id
            LEFT JOIN user_inventory i ON i.id=w.item_id AND i.user_id=w.user_id
            WHERE w.status='review' ORDER BY w.created_at ASC LIMIT 100""")
        rows=await cur.fetchall()
    out=[]
    for r in rows:
        try: linked=json.loads(r[6] or '[]')
        except Exception: linked=[]
        out.append({'id':r[0],'custom_id':r[1],'item_id':r[2],'user_id':r[3],'item_name':r[4],'reasons':r[5],
            'linked_accounts':linked,'created_at':r[7],'display_name':r[8],'username':r[9],'image':r[10],'value_cents':r[11]})
    return {'items':out,'total':len(out)}


@app.post('/api/admin/withdrawal-reviews/{withdrawal_id}/approve')
async def admin_approve_withdrawal_review(withdrawal_id:int,user=Depends(authorized_user)):
    require_admin(user)
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        await con.execute('BEGIN IMMEDIATE'); await ensure_market_withdrawals_schema(con)
        cur=await con.execute("SELECT custom_id,item_id,user_id,hash_name,api_key_slot,status FROM market_withdrawals WHERE id=?",(withdrawal_id,)); row=await cur.fetchone()
        if not row or row[5]!='review':
            await con.rollback(); raise HTTPException(404,'Заявка уже обработана или не найдена')
        custom_id,item_id,uid,hash_name,slot,_=row
        cur=await con.execute('SELECT blocked FROM app_withdrawal_blocks WHERE user_id=?',(uid,)); block=await cur.fetchone()
        if block and int(block[0] or 0):
            await con.rollback(); raise HTTPException(403,'Выводы пользователя заблокированы. Разблокируй их в управлении пользователями.')
        cur=await con.execute('SELECT steam_trade_url FROM user_settings WHERE user_id=?',(uid,)); setting=await cur.fetchone()
        if not setting or not setting[0]:
            await con.rollback(); raise HTTPException(400,'У пользователя отсутствует Steam Trade URL')
        partner,token=parse_steam_trade_url(setting[0])
        cur=await con.execute('SELECT item_name,status,value_cents FROM user_inventory WHERE id=? AND user_id=?',(item_id,uid)); item=await cur.fetchone()
        if not item or item[1]!='withdraw_review':
            await con.rollback(); raise HTTPException(409,'Предмет больше не находится на проверке')
        now=time.time()
        await con.execute("UPDATE market_withdrawals SET status='processing',reviewed_by=?,reviewed_at=?,updated_at=? WHERE id=? AND status='review'",(int(user['id']),now,now,withdrawal_id))
        await con.execute("UPDATE user_inventory SET status='withdraw_processing' WHERE id=? AND user_id=? AND status='withdraw_review'",(item_id,uid))
        await ensure_admin_audit_schema(con)
        await con.execute('INSERT INTO app_admin_audit(admin_id,action,target_user_id,details,created_at) VALUES(?,?,?,?,?)',(int(user['id']),'withdrawal_approved',uid,f'withdrawal={custom_id}; item={hash_name}',now))
        await con.commit()
    async with _market_withdraw_semaphore:
        result=await _process_market_withdrawal(int(uid),int(item_id),item,str(custom_id),partner,token,int(slot or 0))
    return {'ok':True,'result':result}


@app.post('/api/admin/withdrawal-reviews/{withdrawal_id}/block')
async def admin_block_withdrawal_review(withdrawal_id:int,payload:dict,user=Depends(authorized_user)):
    require_admin(user)
    reason=str((payload or {}).get('reason') or 'Подозрительная активность при выводе')[:300]
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        await con.execute('BEGIN IMMEDIATE'); await ensure_market_withdrawals_schema(con)
        cur=await con.execute("SELECT item_id,user_id,status FROM market_withdrawals WHERE id=?",(withdrawal_id,)); row=await cur.fetchone()
        if not row or row[2]!='review':
            await con.rollback(); raise HTTPException(404,'Заявка уже обработана или не найдена')
        item_id,uid,_=row
        if int(uid) in ADMIN_IDS:
            await con.rollback(); raise HTTPException(400,'Нельзя блокировать выводы администратора')
        now=time.time()
        await con.execute("""INSERT INTO app_withdrawal_blocks(user_id,reason,blocked,updated_at,updated_by) VALUES(?,?,1,?,?)
            ON CONFLICT(user_id) DO UPDATE SET reason=excluded.reason,blocked=1,updated_at=excluded.updated_at,updated_by=excluded.updated_by""",(uid,reason,now,int(user['id'])))
        await con.execute("UPDATE market_withdrawals SET status='blocked',reviewed_by=?,reviewed_at=?,updated_at=? WHERE user_id=? AND status='review'",(int(user['id']),now,now,uid))
        await con.execute("UPDATE user_inventory SET status='available' WHERE user_id=? AND status='withdraw_review'",(uid,))
        await ensure_admin_audit_schema(con)
        await con.execute('INSERT INTO app_admin_audit(admin_id,action,target_user_id,details,created_at) VALUES(?,?,?,?,?)',(int(user['id']),'withdrawals_blocked',uid,reason,now))
        await con.commit()
    return {'ok':True,'user_id':uid,'blocked':True}


@app.post('/api/admin/users/{user_id}/withdrawal-block')
async def admin_set_withdrawal_block(user_id:int,payload:dict,user=Depends(authorized_user)):
    require_admin(user)
    blocked=bool((payload or {}).get('blocked'))
    reason=str((payload or {}).get('reason') or ('Блокировка выводов администратором' if blocked else 'Разблокировка выводов администратором'))[:300]
    if blocked and user_id in ADMIN_IDS: raise HTTPException(400,'Нельзя блокировать выводы администратора')
    now=time.time()
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        await ensure_market_withdrawals_schema(con)
        await con.execute("""INSERT INTO app_withdrawal_blocks(user_id,reason,blocked,updated_at,updated_by) VALUES(?,?,?,?,?)
            ON CONFLICT(user_id) DO UPDATE SET reason=excluded.reason,blocked=excluded.blocked,updated_at=excluded.updated_at,updated_by=excluded.updated_by""",(user_id,reason,1 if blocked else 0,now,int(user['id'])))
        if blocked:
            await con.execute("UPDATE market_withdrawals SET status='blocked',reviewed_by=?,reviewed_at=?,updated_at=? WHERE user_id=? AND status='review'",(int(user['id']),now,now,user_id))
            await con.execute("UPDATE user_inventory SET status='available' WHERE user_id=? AND status='withdraw_review'",(user_id,))
        await ensure_admin_audit_schema(con)
        await con.execute('INSERT INTO app_admin_audit(admin_id,action,target_user_id,details,created_at) VALUES(?,?,?,?,?)',(int(user['id']),'withdrawals_blocked' if blocked else 'withdrawals_unblocked',user_id,reason,now))
        await con.commit()
    return {'ok':True,'user_id':user_id,'blocked':blocked}


@app.get('/api/admin/withdrawals')
async def admin_withdrawals(user=Depends(authorized_user)):
    require_admin(user)
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        await ensure_market_withdrawals_schema(con)
        cur=await con.execute("SELECT w.id,w.item_id,w.user_id,w.hash_name,w.price,w.status,w.custom_id,COALESCE(u.first_name,'Игрок'),COALESCE(s.steam_trade_url,'') FROM market_withdrawals w LEFT JOIN users u ON u.user_id=w.user_id LEFT JOIN user_settings s ON s.user_id=w.user_id ORDER BY w.id DESC LIMIT 100")
        rows=await cur.fetchall()
        out=[]
        for r in rows:
            state=await refresh_market_withdrawal(con,(r[6],r[1],r[2],r[3],r[5]))
            out.append({'id':r[0],'item_id':r[1],'user_id':r[2],'name':r[3],'price':r[4],'status':state,'custom_id':r[6],'user_name':r[7],'trade_url':r[8]})
        await con.commit()
    return {'items':out}

@app.post('/api/star-promocode/redeem')
async def redeem_star_promocode(payload:dict,user=Depends(authorized_user)):
    uid=int(user['id']); code=str(payload.get('code','')).strip().upper()[:64]
    if not code: raise HTTPException(400,'Введи промокод')
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        await ensure_app_star_promo_schema(con)
        await con.execute('BEGIN IMMEDIATE')
        cur=await con.execute('SELECT id,reward_cents,max_uses,uses FROM app_star_promos WHERE code=? AND active=1',(code,)); row=await cur.fetchone()
        if not row: await con.rollback(); raise HTTPException(404,'Промокод не найден или отключён')
        if row[3]>=row[2]: await con.rollback(); raise HTTPException(409,'Лимит активаций исчерпан')
        cur=await con.execute('SELECT 1 FROM app_star_promo_redemptions WHERE promo_id=? AND user_id=?',(row[0],uid))
        if await cur.fetchone(): await con.rollback(); raise HTTPException(409,'Ты уже активировал этот промокод')
        await con.execute('INSERT INTO app_star_promo_redemptions(promo_id,user_id,amount_cents) VALUES(?,?,?)',(row[0],uid,row[1]))
        await con.execute('UPDATE app_star_promos SET uses=uses+1 WHERE id=?',(row[0],))
        await con.execute('UPDATE users SET balance_cents=balance_cents+?, total_earned_cents=total_earned_cents+? WHERE user_id=?',(row[1],row[1],uid))
        await con.execute('INSERT INTO ledger(user_id,amount_cents,reason) VALUES(?,?,?)',(uid,row[1],f'Промокод {code}'))
        await con.commit()
    return {'ok':True,'reward_cents':row[1],'message':f'Начислено {row[1]/100:g} 🌑'}


@app.get('/api/admin/star-promocodes')
async def admin_star_promocodes(user=Depends(authorized_user)):
    require_admin(user)
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        await ensure_app_star_promo_schema(con)
        cur=await con.execute('SELECT id,code,reward_cents,max_uses,uses,active FROM app_star_promos ORDER BY id DESC')
        rows=await cur.fetchall()
    return {'promocodes':[{'id':r[0],'code':r[1],'reward_cents':r[2],'max_uses':r[3],'uses':r[4],'active':bool(r[5])} for r in rows]}


@app.post('/api/admin/star-promocodes')
async def admin_create_star_promocode(payload:dict,user=Depends(authorized_user)):
    require_admin(user)
    code=str(payload.get('code','')).strip().upper()[:64]
    try: reward=int(round(float(payload.get('amount',0))*100)); uses=int(payload.get('max_uses',0))
    except (TypeError,ValueError): raise HTTPException(400,'Проверь сумму и количество активаций')
    if not re.fullmatch(r'[A-Z0-9_-]{3,64}',code): raise HTTPException(400,'Код: A-Z, 0-9, _ или -, от 3 до 64 символов')
    if reward<1 or reward>100000000 or uses<1 or uses>1000000: raise HTTPException(400,'Сумма или количество активаций вне допустимого диапазона')
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        await ensure_app_star_promo_schema(con)
        try: await con.execute('INSERT INTO app_star_promos(code,reward_cents,max_uses) VALUES(?,?,?)',(code,reward,uses)); await con.commit()
        except aiosqlite.IntegrityError: await con.rollback(); raise HTTPException(409,'Такой промокод уже существует')
    return {'ok':True,'code':code}


async def ensure_task_schema(con):
    """Idempotent task schema repair for deployments that missed startup migrations."""
    await con.execute("""CREATE TABLE IF NOT EXISTS app_tasks (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        title TEXT NOT NULL,
        description TEXT NOT NULL DEFAULT '',
        reward_cents INTEGER NOT NULL DEFAULT 0,
        active INTEGER NOT NULL DEFAULT 1
    )""")
    cur = await con.execute('PRAGMA table_info(app_tasks)')
    cols = {row[1] for row in await cur.fetchall()}
    # Older databases may have app_tasks without the active flag. Add it with
    # DEFAULT 1 so existing task rows remain visible instead of disappearing
    # from the public task list after a deployment/schema upgrade.
    if 'active' not in cols:
        await con.execute("ALTER TABLE app_tasks ADD COLUMN active INTEGER NOT NULL DEFAULT 1")
        cols.add('active')
    if 'task_type' not in cols:
        await con.execute("ALTER TABLE app_tasks ADD COLUMN task_type TEXT NOT NULL DEFAULT 'manual'")
    if 'channel_username' not in cols:
        await con.execute("ALTER TABLE app_tasks ADD COLUMN channel_username TEXT NOT NULL DEFAULT ''")
    if 'task_link' not in cols:
        await con.execute("ALTER TABLE app_tasks ADD COLUMN task_link TEXT NOT NULL DEFAULT ''")
    if 'channel_photo_url' not in cols:
        await con.execute("ALTER TABLE app_tasks ADD COLUMN channel_photo_url TEXT NOT NULL DEFAULT ''")
    if 'concu_giveaway_code' not in cols:
        await con.execute("ALTER TABLE app_tasks ADD COLUMN concu_giveaway_code TEXT NOT NULL DEFAULT ''")
    await con.execute("""CREATE TABLE IF NOT EXISTS daily_username_claims (
        user_id INTEGER NOT NULL, claim_date TEXT NOT NULL, claimed_at REAL NOT NULL,
        PRIMARY KEY(user_id, claim_date))""")
    await con.execute("CREATE TABLE IF NOT EXISTS task_link_clicks (id INTEGER PRIMARY KEY AUTOINCREMENT, task_id INTEGER NOT NULL, user_id INTEGER NOT NULL, clicked_at REAL NOT NULL)")
    # Keep historical click rows, but collapse duplicate user/task pairs before enforcing unique tracking.
    await con.execute("DELETE FROM task_link_clicks WHERE id NOT IN (SELECT MIN(id) FROM task_link_clicks GROUP BY task_id,user_id)")
    await con.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_task_link_clicks_unique_user ON task_link_clicks(task_id,user_id)")
    await con.execute("""CREATE TABLE IF NOT EXISTS task_submissions (
        id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, task_id INTEGER NOT NULL,
        status TEXT NOT NULL DEFAULT 'pending', submitted_at REAL NOT NULL, reviewed_at REAL NOT NULL DEFAULT 0,
        UNIQUE(user_id,task_id))""")
    await con.execute("""CREATE TABLE IF NOT EXISTS task_claims (
        user_id INTEGER NOT NULL, task_id INTEGER NOT NULL,
        claimed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY(user_id, task_id)
    )""")
    cur = await con.execute('PRAGMA table_info(task_claims)')
    claim_info = await cur.fetchall()
    claim_cols = {row[1] for row in claim_info}

    # Older versions of JAKONI created task_claims with a mandatory
    # `threshold` column. New claims only provide user_id/task_id, so SQLite
    # rejects every INSERT with: NOT NULL constraint failed: task_claims.threshold.
    # Rebuild the table into the current canonical shape while preserving all
    # existing claim records. This migration is safe to run repeatedly.
    if 'threshold' in claim_cols:
        await con.execute("""CREATE TABLE IF NOT EXISTS task_claims__new (
            user_id INTEGER NOT NULL,
            task_id INTEGER NOT NULL,
            claimed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY(user_id, task_id)
        )""")
        if {'user_id', 'task_id'}.issubset(claim_cols):
            if 'claimed_at' in claim_cols:
                await con.execute("""INSERT OR IGNORE INTO task_claims__new(user_id,task_id,claimed_at)
                    SELECT user_id,task_id,COALESCE(CAST(claimed_at AS TEXT),CURRENT_TIMESTAMP)
                    FROM task_claims""")
            else:
                await con.execute("""INSERT OR IGNORE INTO task_claims__new(user_id,task_id)
                    SELECT user_id,task_id FROM task_claims""")
        await con.execute('DROP TABLE task_claims')
        await con.execute('ALTER TABLE task_claims__new RENAME TO task_claims')
        claim_cols = {'user_id', 'task_id', 'claimed_at'}

    if 'user_id' not in claim_cols:
        await con.execute('ALTER TABLE task_claims ADD COLUMN user_id INTEGER NOT NULL DEFAULT 0')
    if 'task_id' not in claim_cols:
        await con.execute('ALTER TABLE task_claims ADD COLUMN task_id INTEGER NOT NULL DEFAULT 0')
    if 'claimed_at' not in claim_cols:
        await con.execute("ALTER TABLE task_claims ADD COLUMN claimed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP")
    await con.execute('''CREATE TABLE IF NOT EXISTS referral_milestone_claims (
        user_id INTEGER PRIMARY KEY, claimed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    )''')
    await con.execute('''CREATE TABLE IF NOT EXISTS referral_50_milestone_claims (
        user_id INTEGER PRIMARY KEY, claimed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    )''')
    await con.commit()


async def verify_task_subscription(task, telegram_user_id):
    """Verify real Telegram membership; supports public usernames and numeric chat IDs."""
    raw_channel = str(task[5] or '').strip()
    if not raw_channel:
        raise HTTPException(400, 'У задания не указан Telegram-канал')
    if not BOT_TOKEN:
        raise HTTPException(503, 'Проверка подписки недоступна: BOT_TOKEN не настроен')

    chat_id = int(raw_channel) if raw_channel.lstrip('-').isdigit() else '@' + raw_channel.lstrip('@')
    url = f'https://api.telegram.org/bot{BOT_TOKEN}/getChatMember'
    try:
        timeout = aiohttp.ClientTimeout(total=15, connect=6)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(url, params={'chat_id': chat_id, 'user_id': int(telegram_user_id)}) as resp:
                data = await resp.json(content_type=None)
        if resp.status != 200 or not data.get('ok'):
            description = str(data.get('description') or 'неизвестная ошибка Telegram')
            print(f'[JAKONI] getChatMember failed for {chat_id}: {description}')
            if 'chat not found' in description.lower():
                raise HTTPException(400, 'Канал не найден. Проверь @username или числовой ID канала.')
            if 'administrator' in description.lower() or 'not enough rights' in description.lower():
                raise HTTPException(400, 'Добавь бота администратором канала, чтобы он мог проверять подписки.')
            raise HTTPException(502, f'Telegram не смог проверить подписку: {description}')

        member = data.get('result') or {}
        status = member.get('status')
        is_member = status in ('creator', 'administrator', 'member') or (status == 'restricted' and bool(member.get('is_member')))
        return bool(is_member)
    except HTTPException:
        raise
    except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
        print(f'[JAKONI] getChatMember network error: {type(exc).__name__}: {exc}')
        raise HTTPException(502, 'Telegram временно не отвечает. Подожди несколько секунд и проверь ещё раз.')
    except Exception as exc:
        print(f'[JAKONI] subscription verification failed: {type(exc).__name__}: {exc}')
        raise HTTPException(502, 'Не удалось проверить подписку. Попробуй ещё раз.')


async def _subscription_case_catalog_items():
    """Return a compact set of real, priced LIS-SKINS items for subscription drops."""
    await ensure_free_case_catalog()
    source = PROMO_FREE_CASE.get('items') or DAILY_FREE_CASE.get('items') or []
    if not source:
        raise HTTPException(503, 'Каталог реальных предметов ещё загружается')
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        names = [str(x[0]) for x in source]
        placeholders = ','.join('?' for _ in names)
        cur = await con.execute(f"""
            SELECT market_hash_name, display_name, image_url, price_cents
            FROM upgrade_catalog
            WHERE market_hash_name IN ({placeholders})
            ORDER BY price_cents ASC, market_hash_name COLLATE NOCASE ASC
        """, names)
        rows = await cur.fetchall()
    if not rows:
        raise HTTPException(503, 'Не удалось получить предметы для кейса. Каталог обновляется.')
    return rows


@app.get('/api/subscription-cases')
async def get_subscription_cases(user=Depends(authorized_user)):
    uid = int(user['id'])
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        cur = await con.execute("SELECT id,title,channel_username,image_path,active,sponsor_url FROM subscription_cases WHERE active=1 ORDER BY id DESC")
        rows = await cur.fetchall()
        cur = await con.execute("SELECT case_id FROM subscription_case_claims WHERE user_id=?", (uid,))
        claimed = {int(r[0]) for r in await cur.fetchall()}
    catalogue_rows = await _subscription_case_catalog_items()
    reward_values = [int(x[3]) for x in catalogue_rows if int(x[3] or 0) > 0]
    reward_min = min(reward_values) if reward_values else 0
    reward_max = max(reward_values) if reward_values else 0
    return {'cases': [
        {'id': int(r[0]), 'title': r[1], 'channel_username': r[2], 'sponsor_url': str(r[5] or '') or ('https://t.me/'+str(r[2]).lstrip('@') if not str(r[2]).lstrip('@').startswith('-100') else ''),
         'image_url': str(r[3] or '') if r[3] else '',
         'claimed': int(r[0]) in claimed,
         'reward_min_cents': reward_min, 'reward_max_cents': reward_max}
        for r in rows
    ]}


@app.get('/api/subscription-cases/{case_id:int}/image')
async def subscription_case_image(case_id: int, user=Depends(authorized_user)):
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        cur = await con.execute(
            "SELECT image_path FROM subscription_cases WHERE id=? AND active=1",
            (case_id,))
        row = await cur.fetchone()
    image_path = str(row[0] or '') if row else ''
    if not image_path.startswith('/static/cases/'):
        raise HTTPException(404, 'Изображение кейса не найдено')
    local_path = (WEB_DIR / image_path.removeprefix('/static/')).resolve()
    cases_root = (WEB_DIR / 'cases').resolve()
    if cases_root not in local_path.parents or not local_path.is_file():
        raise HTTPException(404, 'Файл изображения кейса отсутствует на сервере. Загрузи картинку ещё раз.')
    return FileResponse(local_path, headers={'Cache-Control': 'no-store'})


@app.get('/api/subscription-cases/{case_id:int}')
async def subscription_case_detail(case_id: int, user=Depends(authorized_user)):
    uid = int(user['id'])
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        cur = await con.execute(
            "SELECT id,title,channel_username,image_path FROM subscription_cases WHERE id=? AND active=1",
            (case_id,))
        case = await cur.fetchone()
        cur = await con.execute(
            "SELECT 1 FROM subscription_case_claims WHERE case_id=? AND user_id=?",
            (case_id, uid))
        claimed = await cur.fetchone() is not None
    if not case:
        raise HTTPException(404, 'Кейс не найден или отключён')
    rows = await _subscription_case_catalog_items()
    items = []
    for market_name, display_name, image_url, price in rows:
        name = str(market_name)
        image = str(image_url or '').strip() or await get_catalog_image(name)
        if image and not image.startswith('/static/'):
            image = await cache_skin_image(image, str(display_name or name))
        if not image:
            image = '/api/skin-image?name=' + quote(name, safe='')
        items.append({
            'name': name,
            'display_name': str(display_name or name),
            'image_url': image,
            'price_cents': int(price),
            'chance_percent': round(100 / len(rows), 3)
        })
    return {
        'case': {
            'id': f'subscription_{int(case[0])}',
            'subscription_case_id': int(case[0]),
            'name': str(case[1]),
            'emoji': '🎁',
            'price_cents': 0,
            'image_url': str(case[3] or '') if case[3] else '',
            'claimed': claimed,
            'channel_username': str(case[2])
        },
        'items': items
    }


@app.post('/api/subscription-cases/{case_id:int}/open')
async def open_subscription_case(case_id: int, user=Depends(authorized_user)):
    uid = int(user['id'])
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        cur = await con.execute(
            "SELECT id,title,channel_username FROM subscription_cases WHERE id=? AND active=1",
            (case_id,))
        case = await cur.fetchone()
        if not case:
            raise HTTPException(404, 'Кейс не найден или отключён')
        cur = await con.execute(
            "SELECT 1 FROM subscription_case_claims WHERE case_id=? AND user_id=?",
            (case_id, uid))
        if await cur.fetchone():
            raise HTTPException(409, 'Ты уже открывал этот кейс')

    # Server-side membership check: opening is impossible until Telegram confirms
    # the user is a member of the configured channel.
    if not await verify_task_subscription((None, None, None, None, None, case[2]), uid):
        raise HTTPException(403, 'Сначала подпишись на канал и нажми «Проверить подписку и открыть»')

    rows = await _subscription_case_catalog_items()
    item = random.choice(rows)
    market_name, display_name, image_url, price = item
    name = str(market_name)
    value = int(price)
    if value <= 0:
        raise HTTPException(503, 'У предмета не указана корректная цена')
    image = str(image_url or '').strip() or await get_catalog_image(name)
    if image and not image.startswith('/static/'):
        image = await cache_skin_image(image, str(display_name or name))
    if not image:
        image = '/api/skin-image?name=' + quote(name, safe='')

    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        await con.execute('BEGIN IMMEDIATE')
        cur = await con.execute(
            "SELECT 1 FROM subscription_case_claims WHERE case_id=? AND user_id=?",
            (case_id, uid))
        if await cur.fetchone():
            await con.rollback()
            raise HTTPException(409, 'Ты уже открывал этот кейс')
        cur = await con.execute(
            "INSERT INTO subscription_case_claims(case_id,user_id,item_name,value_cents,claimed_at) VALUES(?,?,?,?,?)",
            (case_id, uid, name, value, time.time()))
        inv = await con.execute(
            "INSERT INTO user_inventory(user_id,item_name,item_image,value_cents,status,source) VALUES(?,?,?,?,?,?)",
            (uid, name, image, value, 'available', f'subscription_case:{case_id}'))
        await con.execute(
            "INSERT INTO drop_feed(user_id,display_name,item_name,item_value,item_image) VALUES(?,?,?,?,?)",
            (uid, user.get('first_name', 'Игрок'), str(display_name or name), value, image))
        await con.execute(
            "INSERT INTO game_actions(user_id,game,amount,detail) VALUES(?,?,?,?)",
            (uid, 'case', 0, json.dumps({'case': f'subscription:{case_id}', 'item': name, 'value': value}, ensure_ascii=False)))
        await con.commit()

    return {
        'ok': True, 'claimed': True,
        'item': {
            'id': inv.lastrowid,
            'name': str(display_name or name),
            'display_name': str(display_name or name),
            'market_hash_name': name,
            'image_url': image,
            'value_cents': value
        }
    }


@app.post('/api/subscription-cases/{case_id:int}/claim')
async def claim_subscription_case(case_id: int, user=Depends(authorized_user)):
    # Backwards-compatible alias; still performs Telegram membership validation.
    return await open_subscription_case(case_id, user)


@app.get('/api/admin/subscription-cases')
async def admin_get_subscription_cases(user=Depends(authorized_user)):
    require_admin(user)
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        cur=await con.execute("SELECT c.id,c.title,c.channel_username,c.image_path,c.active,(SELECT COUNT(*) FROM subscription_case_claims x WHERE x.case_id=c.id) FROM subscription_cases c ORDER BY c.id DESC")
        rows=await cur.fetchall()
    return {'cases':[{'id':r[0],'title':r[1],'channel_username':r[2],'image_url':r[3],'active':bool(r[4]),'claims':int(r[5] or 0)} for r in rows]}

@app.post('/api/admin/subscription-cases')
async def admin_create_subscription_case(payload:dict,user=Depends(authorized_user)):
    require_admin(user)
    import uuid
    title=str(payload.get('title','')).strip()[:100]
    channel=str(payload.get('channel_username','')).strip()[:100]
    if channel.startswith('@'): channel=channel[1:]
    if channel.startswith('https://t.me/'): channel=channel.rsplit('/',1)[-1].split('?',1)[0]
    sponsor_url=str(payload.get('sponsor_url') or '').strip()[:500]
    if not title or not channel: raise HTTPException(400,'Укажи название кейса и ID/username канала для проверки')
    if not (re.fullmatch(r'[A-Za-z0-9_]{5,32}',channel) or re.fullmatch(r'-100\d{5,20}',channel)):
        raise HTTPException(400,'Для проверки укажи @username или числовой ID канала')
    image_data=str(payload.get('image_base64',''))
    if sponsor_url and not re.fullmatch(r'https://t\.me/(?:\+[A-Za-z0-9_-]+|[A-Za-z0-9_]{5,32}(?:\?[^\s]*)?)',sponsor_url):
        raise HTTPException(400,'Ссылка спонсора должна быть вида https://t.me/...')
    try:
        header, encoded = image_data.split(',', 1)
        raw = base64.b64decode(encoded, validate=True)
    except Exception:
        raise HTTPException(400,'Некорректное изображение')
    is_png = raw.startswith(b'\x89PNG\r\n\x1a\n')
    is_jpeg = raw.startswith(b'\xff\xd8\xff')
    is_webp = len(raw) >= 12 and raw[8:12] == b'WEBP'
    if not (is_png or is_jpeg or is_webp):
        raise HTTPException(400,'Поддерживаются PNG, JPG и WEBP')
    if len(raw)>8*1024*1024:
        raise HTTPException(400,'Изображение должно быть до 8 МБ')
    folder=WEB_DIR/'cases'; folder.mkdir(parents=True,exist_ok=True)
    ext='png' if is_png else ('webp' if is_webp else 'jpg')
    filename=f'subscription_{uuid.uuid4().hex[:12]}.{ext}'
    (folder/filename).write_bytes(raw)
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        cur=await con.execute("INSERT INTO subscription_cases(title,channel_username,image_path,active,created_at,sponsor_url) VALUES(?,?,?,1,?,?)",(title,channel,'/static/cases/'+filename,time.time(),sponsor_url or ('https://t.me/'+channel if not channel.startswith('-100') else '')))
        await con.commit()
    return {'ok':True,'id':cur.lastrowid,'image_url':'/static/cases/'+filename}

@app.post('/api/admin/subscription-cases/{case_id:int}/image')
async def admin_replace_subscription_case_image(case_id: int, payload: dict, user=Depends(authorized_user)):
    require_admin(user)
    image_data = str(payload.get('image_base64', ''))
    try:
        header, encoded = image_data.split(',', 1)
        raw = base64.b64decode(encoded, validate=True)
    except Exception:
        raise HTTPException(400, 'Некорректное изображение')
    is_png = raw.startswith(b'\x89PNG\r\n\x1a\n')
    is_jpeg = raw.startswith(b'\xff\xd8\xff')
    is_webp = len(raw) >= 12 and raw[8:12] == b'WEBP'
    if not (is_png or is_jpeg or is_webp):
        raise HTTPException(400, 'Поддерживаются PNG, JPG и WEBP')
    if len(raw) > 8 * 1024 * 1024:
        raise HTTPException(400, 'Изображение должно быть до 8 МБ')
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        cur = await con.execute('SELECT image_path FROM subscription_cases WHERE id=?', (case_id,))
        row = await cur.fetchone()
        if not row:
            raise HTTPException(404, 'Кейс не найден')
        import uuid
        folder = WEB_DIR / 'cases'
        folder.mkdir(parents=True, exist_ok=True)
        ext = 'png' if is_png else ('webp' if is_webp else 'jpg')
        filename = f'subscription_{case_id}_{uuid.uuid4().hex[:10]}.{ext}'
        (folder / filename).write_bytes(raw)
        await con.execute('UPDATE subscription_cases SET image_path=? WHERE id=?',
                          ('/static/cases/' + filename, case_id))
        await con.commit()
    return {'ok': True, 'image_url': '/static/cases/' + filename}


@app.patch('/api/admin/subscription-cases/{case_id:int}')
async def admin_toggle_subscription_case(case_id:int,payload:dict,user=Depends(authorized_user)):
    require_admin(user)
    active=1 if payload.get('active') else 0
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        cur=await con.execute("UPDATE subscription_cases SET active=? WHERE id=?",(active,case_id))
        await con.commit()
    if cur.rowcount<1: raise HTTPException(404,'Кейс не найден')
    return {'ok':True}

@app.get('/api/tasks/{task_id:int}/click')
async def track_task_click(task_id: int, user=Depends(authorized_user)):
    """Record an authenticated task-link click and redirect to its configured destination."""
    uid = int(user['id'])
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        await ensure_task_schema(con)
        cur = await con.execute("SELECT COALESCE(task_link,''), COALESCE(channel_username,'') FROM app_tasks WHERE id=? AND active=1", (task_id,))
        row = await cur.fetchone()
        if not row:
            raise HTTPException(404, 'Задание не найдено')
        target = str(row[0] or '').strip()
        channel = str(row[1] or '').strip().lstrip('@')
        if not target and channel:
            target = 'https://t.me/' + quote(channel, safe='_')
        if not target:
            raise HTTPException(404, 'У задания нет ссылки')
        if not (target.startswith('https://t.me/') or target.startswith('https://telegram.me/') or target.startswith('https://')):
            raise HTTPException(400, 'Недопустимая ссылка задания')
        await con.execute("CREATE TABLE IF NOT EXISTS task_link_clicks (id INTEGER PRIMARY KEY AUTOINCREMENT, task_id INTEGER NOT NULL, user_id INTEGER NOT NULL, clicked_at REAL NOT NULL)")
        await con.execute("INSERT OR IGNORE INTO task_link_clicks(task_id,user_id,clicked_at) VALUES(?,?,?)", (task_id, uid, time.time()))
        await con.commit()
    # Return the destination as JSON. Telegram WebView should open t.me via
    # WebApp.openTelegramLink; opening this API endpoint as a browser URL can
    # leave users on the Railway JSON response instead of Telegram.
    return {'ok': True, 'url': target}


@app.get('/api/tasks')
async def get_tasks(user=Depends(authorized_user)):
    uid = int(user['id'])
    try:
        async with aiosqlite.connect(DB_PATH, timeout=30) as con:
            await ensure_task_schema(con)
            cur = await con.execute('''
                SELECT id,title,description,reward_cents,
                       COALESCE(task_type,'manual'),COALESCE(channel_username,''),COALESCE(task_link,''),COALESCE(channel_photo_url,''),COALESCE(concu_giveaway_code,'')
                FROM app_tasks WHERE active=1 ORDER BY id DESC
            ''')
            rows = await cur.fetchall()
            cur = await con.execute('SELECT task_id FROM task_claims WHERE user_id=?', (uid,))
            claimed = {int(row[0]) for row in await cur.fetchall()}
            cur = await con.execute("SELECT task_id FROM task_submissions WHERE user_id=? AND status='pending'", (uid,))
            pending = {int(row[0]) for row in await cur.fetchall()}
        return {'tasks': [{
            'id': int(r[0]), 'title': r[1], 'description': r[2],
            'reward_cents': int(r[3] or 0), 'task_type': r[4],
            'channel_username': r[5], 'task_link': r[6], 'click_url': (f'/api/tasks/{int(r[0])}/click' if (r[6] or r[5]) else ''), 'channel_photo_url': (f'/api/tasks/{int(r[0])}/channel-photo' if r[7] else ''), 'concu_giveaway_code': r[8], 'completed': int(r[0]) in claimed, 'pending': int(r[0]) in pending
        } for r in rows]}
    except Exception as exc:
        print(f'[JAKONI] GET /api/tasks failed: {type(exc).__name__}: {exc}')
        raise HTTPException(500, 'Не удалось загрузить задания. Проверь схему app_tasks/task_claims в SQLite.')


@app.post('/api/tasks/{task_id:int}/claim')
async def claim_task(task_id: int, user=Depends(authorized_user)):
    uid = int(user['id'])
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        await ensure_task_schema(con)
        cur = await con.execute(
            "SELECT id,title,description,reward_cents,COALESCE(task_type,'manual'),COALESCE(channel_username,'') FROM app_tasks WHERE id=? AND active=1",
            (task_id,)
        )
        task = await cur.fetchone()
        if not task:
            raise HTTPException(404, 'Задание не найдено или уже выключено')

        task_type = str(task[4] or 'manual')
        channel = str(task[5] or '').strip()
        task_title = str(task[1] or '')
        task_description = str(task[2] or '')
        task_text = f"{task_title} {task_description}".casefold()
        task_text_compact = re.sub(r'[^a-z0-9]', '', task_text)
        # Older versions allowed this task to be created as a generic/manual task.
        # Detect it by the required bot tag as well as supporting an explicit type.
        requires_jakoni_tag = (
            task_type in ('telegram_username', 'username_tag', 'telegram_name')
            or 'jakonigiftsbot' in task_text_compact
        )
        if requires_jakoni_tag and not has_jakoni_bot_tag(user):
            raise HTTPException(
                403,
                'Не найден @jakonigifts_bot в имени, фамилии или username Telegram. Добавь тег и заново открой Mini App.'
            )

        # All Telegram checks happen before the reward transaction. A failed check
        # never creates a claim and never changes the user's balance.
        if task_type == 'telegram_subscription':
            if not await verify_task_subscription(task, uid):
                raise HTTPException(403, 'Подписка не найдена. Подпишись на канал и нажми «Проверить» ещё раз.')

        elif task_type == 'telegram_boost':
            if not channel:
                raise HTTPException(400, 'У задания не указан канал для буста')
            if not BOT_TOKEN:
                raise HTTPException(503, 'Проверка буста недоступна: BOT_TOKEN не настроен')
            chat_id = int(channel) if channel.lstrip('-').isdigit() else '@' + channel.lstrip('@')
            try:
                timeout = aiohttp.ClientTimeout(total=15, connect=6)
                async with aiohttp.ClientSession(timeout=timeout) as session:
                    async with session.get(
                        f'https://api.telegram.org/bot{BOT_TOKEN}/getUserChatBoosts',
                        params={'chat_id': chat_id, 'user_id': uid}
                    ) as resp:
                        boost_data = await resp.json(content_type=None)
                if resp.status != 200 or not boost_data.get('ok'):
                    description = str(boost_data.get('description') or 'неизвестная ошибка Telegram')
                    print(f'[JAKONI] getUserChatBoosts failed for {chat_id}: {description}')
                    raise HTTPException(502, f'Telegram не смог проверить буст: {description}')
                boosts = (boost_data.get('result') or {}).get('boosts') or []
                if not boosts:
                    raise HTTPException(403, 'Буст от твоего аккаунта не найден. Сначала бусти канал, затем проверь снова.')
            except HTTPException:
                raise
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                print(f'[JAKONI] boost verification network error: {type(exc).__name__}: {exc}')
                raise HTTPException(502, 'Telegram временно не отвечает при проверке буста. Попробуй ещё раз.')

        elif task_type in ('telegram_vote', 'manual', 'concu_giveaway'):
            # Generic/manual tasks and votes cannot be verified automatically.
            # Send them to the admin review queue; never pay on a bare click.
            await con.execute('BEGIN IMMEDIATE')
            try:
                cur = await con.execute('SELECT 1 FROM task_claims WHERE user_id=? AND task_id=?', (uid, task_id))
                if await cur.fetchone():
                    await con.rollback()
                    return {'ok': True, 'completed': True, 'message': 'Задание уже подтверждено'}
                cur = await con.execute("SELECT id,status FROM task_submissions WHERE user_id=? AND task_id=?", (uid, task_id))
                submission = await cur.fetchone()
                if submission and submission[1] == 'pending':
                    await con.rollback()
                    return {'ok': True, 'pending': True, 'message': 'Заявка уже находится на проверке'}
                if submission:
                    await con.execute("UPDATE task_submissions SET status='pending',submitted_at=?,reviewed_at=0 WHERE id=?", (time.time(), submission[0]))
                else:
                    await con.execute("INSERT INTO task_submissions(user_id,task_id,status,submitted_at) VALUES(?,?,'pending',?)", (uid, task_id, time.time()))
                await con.commit()
                return {'ok': True, 'pending': True, 'message': 'Заявка отправлена на проверку выполнения задания'}
            except Exception as exc:
                await con.rollback()
                print(f'[JAKONI] vote submission failed: {type(exc).__name__}: {exc}')
                raise HTTPException(500, 'Не удалось отправить заявку. Попробуй ещё раз.')

        elif task_type == 'giveaway':
            # Participation is stored once and intentionally does not pay the task reward.
            await con.execute('BEGIN IMMEDIATE')
            try:
                cur = await con.execute('INSERT OR IGNORE INTO task_claims(user_id,task_id,claimed_at) VALUES(?,?,?)', (uid, task_id, time.strftime('%Y-%m-%d %H:%M:%S', time.gmtime())))
                await con.commit()
                return {'ok': True, 'completed': True, 'participating': True,
                        'message': 'Ты зарегистрирован в розыгрыше!' if cur.rowcount else 'Ты уже участвуешь в розыгрыше.'}
            except Exception as exc:
                await con.rollback()
                print(f'[JAKONI] giveaway registration failed: {type(exc).__name__}: {exc}')
                raise HTTPException(500, 'Не удалось зарегистрировать участие. Попробуй ещё раз.')

        # Manual tasks are intentionally claimable by the user; subscription and boost
        # tasks must pass their server-side Telegram checks above.
        reward = int(task[3] or 0)
        reason = f'Награда за задание #{task_id}'
        await con.execute('BEGIN IMMEDIATE')
        try:
            cur = await con.execute('SELECT claimed_at FROM task_claims WHERE user_id=? AND task_id=?', (uid, task_id))
            existing = await cur.fetchone()
            if existing:
                cur = await con.execute('SELECT 1 FROM ledger WHERE user_id=? AND reason=? LIMIT 1', (uid, reason))
                already_paid = await cur.fetchone()
                if already_paid:
                    await con.rollback()
                    raise HTTPException(409, 'Задание уже выполнено')
                # Legacy repair: only restore a missing task-specific credit when the old
                # generic ledger does not already account for all saved claims.
                cur = await con.execute("SELECT COUNT(*) FROM ledger WHERE user_id=? AND reason='Награда за задание'", (uid,))
                legacy_rewards = int((await cur.fetchone())[0] or 0)
                cur = await con.execute('SELECT COUNT(*) FROM task_claims WHERE user_id=?', (uid,))
                total_claims = int((await cur.fetchone())[0] or 0)
                if legacy_rewards >= total_claims:
                    await con.rollback()
                    raise HTTPException(409, 'Задание уже выполнено')
                balance_cur = await con.execute('UPDATE users SET balance_cents=balance_cents+?,total_earned_cents=total_earned_cents+? WHERE user_id=?', (reward, reward, uid))
                if balance_cur.rowcount != 1:
                    raise RuntimeError(f'User row {uid} not found while repairing task reward')
                await con.execute('INSERT INTO ledger(user_id,amount_cents,reason) VALUES(?,?,?)', (uid, reward, reason))
                await con.commit()
                return {'ok': True, 'reward_cents': reward, 'repaired': True}

            await con.execute('INSERT INTO task_claims(user_id,task_id) VALUES(?,?)', (uid, task_id))
            balance_cur = await con.execute('UPDATE users SET balance_cents=balance_cents+?,total_earned_cents=total_earned_cents+? WHERE user_id=?', (reward, reward, uid))
            if balance_cur.rowcount != 1:
                raise RuntimeError(f'User row {uid} not found while crediting task reward')
            await con.execute('INSERT INTO ledger(user_id,amount_cents,reason) VALUES(?,?,?)', (uid, reward, reason))
            await con.commit()
        except HTTPException:
            raise
        except Exception as exc:
            await con.rollback()
            print(f'[JAKONI] claim_task failed: {type(exc).__name__}: {exc}')
            raise HTTPException(500, 'Не удалось начислить награду. Попробуй ещё раз.')

    return {'ok': True, 'reward_cents': reward}


@app.get('/api/tasks/referrals-10')
async def referral_milestone_status(user=Depends(authorized_user)):
    uid = int(user['id'])
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        await ensure_task_schema(con)
        cur = await con.execute('SELECT COUNT(*) FROM users WHERE referrer_id=?', (uid,))
        count = int((await cur.fetchone())[0] or 0)
        cur = await con.execute('SELECT 1 FROM referral_milestone_claims WHERE user_id=?', (uid,))
        claimed = bool(await cur.fetchone())
    return {'referrals': count, 'required': 10, 'reward_cents': 10000, 'claimed': claimed, 'eligible': count >= 10}


@app.post('/api/tasks/referrals-10/claim')
async def claim_referral_milestone(user=Depends(authorized_user)):
    uid = int(user['id'])
    reward = 10000
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        await ensure_task_schema(con)
        await con.execute('BEGIN IMMEDIATE')
        cur = await con.execute('SELECT COUNT(*) FROM users WHERE referrer_id=?', (uid,))
        count = int((await cur.fetchone())[0] or 0)
        if count < 10:
            await con.rollback()
            raise HTTPException(400, f'Нужно пригласить ещё {10-count} друзей')
        cur = await con.execute('SELECT 1 FROM referral_milestone_claims WHERE user_id=?', (uid,))
        if await cur.fetchone():
            await con.rollback()
            raise HTTPException(409, 'Награда за 10 приглашённых уже получена')
        cur = await con.execute('UPDATE users SET balance_cents=balance_cents+?, total_earned_cents=total_earned_cents+? WHERE user_id=?', (reward,reward,uid))
        if cur.rowcount != 1:
            await con.rollback()
            raise HTTPException(404, 'Пользователь не найден')
        await con.execute('INSERT INTO referral_milestone_claims(user_id) VALUES(?)', (uid,))
        await con.execute('INSERT INTO ledger(user_id,amount_cents,reason) VALUES(?,?,?)', (uid,reward,'Награда за 10 приглашённых друзей'))
        await con.commit()
    return {'ok': True, 'reward_cents': reward, 'claimed': True}


@app.get('/api/tasks/referrals-50')
async def referral_50_milestone_status(user=Depends(authorized_user)):
    uid=int(user['id'])
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        await ensure_task_schema(con)
        cur=await con.execute('SELECT COUNT(*) FROM users WHERE referrer_id=?',(uid,))
        count=int((await cur.fetchone())[0] or 0)
        cur=await con.execute('SELECT 1 FROM referral_50_milestone_claims WHERE user_id=?',(uid,))
        claimed=bool(await cur.fetchone())
    return {'referrals':count,'required':50,'reward_cents':70000,'claimed':claimed,'eligible':count>=50}


@app.post('/api/tasks/referrals-50/claim')
async def claim_referral_50_milestone(user=Depends(authorized_user)):
    uid=int(user['id']); reward=70000
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        await ensure_task_schema(con)
        await con.execute('BEGIN IMMEDIATE')
        cur=await con.execute('SELECT COUNT(*) FROM users WHERE referrer_id=?',(uid,))
        count=int((await cur.fetchone())[0] or 0)
        if count<50:
            await con.rollback(); raise HTTPException(400,f'Нужно пригласить ещё {50-count} друзей')
        cur=await con.execute('SELECT 1 FROM referral_50_milestone_claims WHERE user_id=?',(uid,))
        if await cur.fetchone():
            await con.rollback(); raise HTTPException(409,'Награда за 50 приглашённых уже получена')
        cur=await con.execute('UPDATE users SET balance_cents=balance_cents+?, total_earned_cents=total_earned_cents+? WHERE user_id=?',(reward,reward,uid))
        if cur.rowcount!=1:
            await con.rollback(); raise HTTPException(404,'Пользователь не найден')
        await con.execute('INSERT INTO referral_50_milestone_claims(user_id) VALUES(?)',(uid,))
        await con.execute('INSERT INTO ledger(user_id,amount_cents,reason) VALUES(?,?,?)',(uid,reward,'Награда за 50 приглашённых друзей'))
        await con.commit()
    return {'ok':True,'reward_cents':reward,'claimed':True}


def has_jakoni_bot_tag(user):
    """Check the required @jakonigifts_bot tag in Telegram profile fields."""
    if not isinstance(user, dict):
        return False
    for field in ('first_name', 'last_name', 'username'):
        value = user.get(field)
        if value is None:
            continue
        # Telegram profile fields are strings; tolerate harmless formatting
        # differences such as @, underscore, dots, spaces and letter case.
        normalized = re.sub(r'[^a-z0-9]', '', str(value).casefold())
        if 'jakonigiftsbot' in normalized:
            return True
    return False


@app.get('/api/tasks/daily-username')
async def daily_username_status(user=Depends(authorized_user)):
    uid = int(user['id'])
    eligible = has_jakoni_bot_tag(user)
    today = time.strftime('%Y-%m-%d', time.gmtime())
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        await ensure_task_schema(con)
        cur = await con.execute('SELECT 1 FROM daily_username_claims WHERE user_id=? AND claim_date=?', (uid,today))
        claimed = bool(await cur.fetchone())
    return {'eligible': eligible, 'claimed': claimed, 'reward_cents': 1000, 'claim_date': today}


@app.post('/api/tasks/daily-username/claim')
async def claim_daily_username(user=Depends(authorized_user)):
    uid = int(user['id'])
    if not has_jakoni_bot_tag(user):
        raise HTTPException(403, 'Добавь @jakonigifts_bot в имя, фамилию или username Telegram, затем полностью закрой и заново открой Mini App')
    today = time.strftime('%Y-%m-%d', time.gmtime())
    reward = 1000
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        await ensure_task_schema(con)
        await con.execute('BEGIN IMMEDIATE')
        try:
            cur = await con.execute('SELECT 1 FROM daily_username_claims WHERE user_id=? AND claim_date=?', (uid,today))
            if await cur.fetchone():
                await con.rollback()
                raise HTTPException(409, 'Награда за сегодня уже получена')
            cur = await con.execute('UPDATE users SET balance_cents=balance_cents+?, total_earned_cents=total_earned_cents+? WHERE user_id=?', (reward,reward,uid))
            if cur.rowcount != 1:
                raise RuntimeError('Профиль пользователя не найден в таблице users')
            await con.execute('INSERT INTO daily_username_claims(user_id,claim_date,claimed_at) VALUES(?,?,?)', (uid,today,time.time()))
            await con.execute('INSERT INTO ledger(user_id,amount_cents,reason) VALUES(?,?,?)', (uid,reward,'Ежедневная награда за @jakonigifts_bot'))
            await con.commit()
        except HTTPException:
            raise
        except Exception as exc:
            await con.rollback()
            print(f'[JAKONI] daily username claim failed: {type(exc).__name__}: {exc}')
            raise HTTPException(500, 'Не удалось начислить ежедневную награду')
    return {'ok': True, 'reward_cents': reward}


@app.post('/api/race/join')
async def join_referral_race(user=Depends(authorized_user)):
    uid = int(user['id']); now = time.time()
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        await touch_app_user_profile(con, user)
        cur = await con.execute('SELECT active,ends_at FROM race_settings WHERE id=1')
        cfg = await cur.fetchone()
        if not cfg or not cfg[0] or now >= float(cfg[1] or 0):
            await con.execute('UPDATE race_settings SET active=0 WHERE id=1')
            await con.commit()
            raise HTTPException(400, 'Реферальная гонка сейчас не запущена')
        await con.execute('INSERT OR IGNORE INTO race_participants(user_id,joined_at) VALUES(?,?)',(uid,now))
        await con.commit()
    return {'ok': True, 'joined': True, 'message': 'Ты участвуешь в реферальной гонке!'}


@app.get('/api/race')
async def referral_race(mode: str = 'weekly', user=Depends(authorized_user)):
    mode = 'all' if mode == 'all' else 'weekly'
    uid = int(user['id'])
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        await touch_app_user_profile(con, user)
        cur = await con.execute('SELECT 1 FROM race_participants WHERE user_id=?', (uid,))
        joined = bool(await cur.fetchone())
        cur = await con.execute('SELECT started_at,ends_at,active FROM race_settings WHERE id=1')
        cfg = await cur.fetchone() or (0,0,0)
        now = time.time()
        active = bool(cfg[2]) and now < float(cfg[1] or 0)
        if bool(cfg[2]) and not active:
            await con.execute('UPDATE race_settings SET active=0 WHERE id=1'); await con.commit()
        if active or float(cfg[1] or 0) > 0:
            date_filter = "AND CAST(strftime('%s',r.created_at) AS INTEGER) <= ? AND CAST(strftime('%s',r.created_at) AS INTEGER) >= MAX(?,CAST(rp.joined_at AS INTEGER))"
            date_params = (int(cfg[1]), int(cfg[0]))
        elif mode == 'weekly':
            date_filter = "AND datetime(r.created_at) >= datetime('now','-7 days')"
            date_params = ()
        else:
            date_filter = ''
            date_params = ()
        cur = await con.execute(f"""SELECT rp.user_id,
                COALESCE(NULLIF(p.display_name,''),NULLIF(p.username,''),'Участник') AS display_name,
                COALESCE(p.username,''),COALESCE(p.photo_url,''),COUNT(r.user_id) AS refs,
                COALESCE(rp.extra_referrals,0),COALESCE(rp.extra_points,0)
            FROM race_participants rp
            JOIN users u ON u.user_id=rp.user_id AND u.is_active=1
            LEFT JOIN app_user_profiles p ON p.user_id=rp.user_id
            LEFT JOIN users r ON r.referrer_id=rp.user_id AND r.is_active=1
                AND EXISTS (SELECT 1 FROM app_user_profiles rprof WHERE rprof.user_id=r.user_id AND rprof.last_seen_at>=?) {date_filter}
            GROUP BY rp.user_id,p.display_name,p.username,p.photo_url,rp.extra_referrals,rp.extra_points
            ORDER BY (refs+COALESCE(rp.extra_referrals,0)) DESC,
                     (refs*100+COALESCE(rp.extra_referrals,0)*100+COALESCE(rp.extra_points,0)) DESC,
                     rp.joined_at ASC LIMIT 50""", (now - 3*86400,) + date_params)
        rows = await cur.fetchall()
        cur = await con.execute('SELECT place,reward_cents,prize_type,skin_name,skin_image_url FROM race_prizes ORDER BY place LIMIT 10')
        prizes = await cur.fetchall()
    prize_map = {int(x[0]): x for x in prizes}
    leaderboard = []
    for i, row in enumerate(rows):
        place = i + 1
        raw_name = (row[1] or row[2] or 'Участник').strip()
        # Показываем только первое слово Telegram-имени, как в макете.
        display_name = raw_name if raw_name else (row[2] or 'Участник')
        prize = prize_map.get(place, (place, 0, 'coins', '', ''))
        refs = int(row[4] or 0) + int(row[5] or 0)
        extra_points = int(row[6] or 0)
        leaderboard.append({
            'place': place,
            'telegram_id': int(row[0]),
            'name': display_name,
            'username': row[2] or '',
            'avatar': row[3] or '',
            'referrals': refs,
            'points': refs * 100 + extra_points,
            'prize_cents': int(prize[1] or 0),
            'prize_type': prize[2] or 'coins',
            'skin_name': prize[3] or 'Скин',
            'skin_image_url': ('/api/skin-image?name=' + quote(str(prize[3] or ''), safe='')) if prize[3] else ''
        })
    return {
        'mode': mode,
        'joined': joined,
        'race': {'active':active,'started_at':float(cfg[0] or 0),'ends_at':float(cfg[1] or 0),'remaining_seconds':max(0,int(float(cfg[1] or 0)-now))},
        'leaderboard': leaderboard,
        'prizes': [{'place': p, 'reward_cents': v, 'prize_type': t or 'coins', 'skin_name': sn or '', 'skin_image_url': ('/api/skin-image?name=' + quote(str((prize_map.get(int(p)) or (0,0,'','',''))[3] or ''), safe='')) if (prize_map.get(int(p)) or (0,0,'','',''))[3] else ''} for p, v, t, sn, *_ in prizes]
    }


@app.post('/api/promocode/redeem')
async def redeem_promocode(payload: dict, user=Depends(authorized_user)):
    await ensure_free_case_catalog()
    uid = int(user['id'])
    code = str(payload.get('code', '')).strip().upper()[:64]
    if not code:
        raise HTTPException(400, 'Введи промокод')
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        await ensure_promocode_schema(con)
        await con.execute('BEGIN IMMEDIATE')
        cur = await con.execute("SELECT id,code,case_id,max_uses,uses FROM app_case_promo_codes WHERE code=? AND active=1", (code,))
        promo = await cur.fetchone()
        if not promo:
            await con.rollback(); raise HTTPException(404, 'Промокод не найден или отключён')
        if int(promo[4]) >= int(promo[3]):
            await con.rollback(); raise HTTPException(409, 'Лимит активаций промокода исчерпан')
        cur = await con.execute('SELECT 1 FROM app_case_promo_redemptions WHERE promo_id=? AND user_id=?', (promo[0], uid))
        if await cur.fetchone():
            await con.rollback(); raise HTTPException(409, 'Ты уже активировал этот промокод')
        case = next((c for c in (CASES + [PROMO_FREE_CASE, DAILY_FREE_CASE]) if c['id'] == promo[2]), None)
        if not case and promo[2] == PROMO_FREE_CASE['id']:
            case = PROMO_FREE_CASE
        if not case:
            await con.rollback(); raise HTTPException(400, 'Кейс промокода больше не существует')
        drop = pick_item(case)
        hash_name = market_hash_name(drop['name'], drop['kind'])
        value = int(drop['value']); image = await get_catalog_image(hash_name) or await get_catalog_image(drop['name']); price_source = 'lis_skins_real_price_4_15_rub'
        if image and not image.startswith('/static/skins/'):
            image = await cache_skin_image(image, drop['name'])
        await con.execute('INSERT INTO app_case_promo_redemptions(promo_id,user_id) VALUES(?,?)', (promo[0], uid))
        await con.execute('UPDATE app_case_promo_codes SET uses=uses+1 WHERE id=?', (promo[0],))
        await con.execute('INSERT INTO user_inventory(user_id,item_name,item_image,value_cents,status,source) VALUES(?,?,?,?,?,?)', (uid, hash_name, image, value, 'available', f'promo:{code}:{price_source}'))
        await con.execute('INSERT INTO drop_feed(user_id,display_name,item_name,item_value,item_image) VALUES(?,?,?,?,?)', (uid, user.get('first_name', 'Игрок'), drop['name'], value, image))
        await con.execute('INSERT INTO game_actions(user_id,game,amount,detail) VALUES(?,?,?,?)', (uid, 'promo_case', 0, json.dumps({'code': code, 'case': case['id'], 'item': drop['name'], 'value': value}, ensure_ascii=False)))
        await con.commit()
    return {'ok': True, 'code': code, 'case_name': case['name'], 'item': {'name': drop['name'], 'image_url': image, 'value_cents': value}}



async def ensure_promocode_schema(con):
    """Создаёт и безопасно мигрирует таблицы промокодов, сохраняя старые записи."""
    await con.execute('BEGIN IMMEDIATE')
    try:
        cur = await con.execute('PRAGMA table_info(race_prizes)')
        race_columns = {row[1] for row in await cur.fetchall()}
        if 'prize_type' not in race_columns:
            await con.execute("ALTER TABLE race_prizes ADD COLUMN prize_type TEXT NOT NULL DEFAULT 'coins'")
        if 'skin_name' not in race_columns:
            await con.execute("ALTER TABLE race_prizes ADD COLUMN skin_name TEXT NOT NULL DEFAULT ''")

        await con.execute("""
            CREATE TABLE IF NOT EXISTS daily_case_claims (
                user_id INTEGER PRIMARY KEY,
                claimed_at REAL NOT NULL
            )
        """)

        await con.execute("""
            CREATE TABLE IF NOT EXISTS app_case_promo_codes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                code TEXT NOT NULL UNIQUE,
                case_id TEXT NOT NULL,
                max_uses INTEGER NOT NULL DEFAULT 1,
                uses INTEGER NOT NULL DEFAULT 0,
                active INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)

        cur = await con.execute('PRAGMA table_info(app_case_promo_codes)')
        info = await cur.fetchall()
        columns = {row[1] for row in info}
        id_is_primary_key = any(row[1] == 'id' and int(row[5] or 0) == 1 for row in info)
        required = {'id', 'code', 'case_id', 'max_uses', 'uses', 'active', 'created_at'}

        # Старые версии могли создать app_case_promo_codes без id. CREATE TABLE IF NOT EXISTS
        # такую таблицу не меняет, поэтому пересобираем её в правильном формате.
        if not required.issubset(columns) or not id_is_primary_key:
            if 'code' not in columns or 'case_id' not in columns:
                raise RuntimeError(
                    'Таблица app_case_promo_codes не содержит обязательные поля code/case_id; '
                    'автоматическая миграция остановлена для защиты данных.'
                )

            id_expr = 'id' if 'id' in columns else 'rowid'
            max_uses_expr = 'COALESCE(max_uses, 1)' if 'max_uses' in columns else '1'
            uses_expr = 'COALESCE(uses, 0)' if 'uses' in columns else '0'
            active_expr = 'COALESCE(active, 1)' if 'active' in columns else '1'
            created_expr = 'COALESCE(created_at, CURRENT_TIMESTAMP)' if 'created_at' in columns else 'CURRENT_TIMESTAMP'

            await con.execute('DROP TABLE IF EXISTS app_case_promo_codes__new')
            await con.execute("""
                CREATE TABLE app_case_promo_codes__new (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    code TEXT NOT NULL UNIQUE,
                    case_id TEXT NOT NULL,
                    max_uses INTEGER NOT NULL DEFAULT 1,
                    uses INTEGER NOT NULL DEFAULT 0,
                    active INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                )
            """)
            await con.execute(f"""
                INSERT INTO app_case_promo_codes__new
                    (id, code, case_id, max_uses, uses, active, created_at)
                SELECT {id_expr}, code, case_id, {max_uses_expr}, {uses_expr},
                       {active_expr}, {created_expr}
                FROM app_case_promo_codes
                ORDER BY rowid
            """)
            await con.execute('DROP TABLE app_case_promo_codes')
            await con.execute('ALTER TABLE app_case_promo_codes__new RENAME TO app_case_promo_codes')

        await con.execute("""
            CREATE TABLE IF NOT EXISTS app_case_promo_redemptions (
                promo_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                redeemed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY(promo_id, user_id)
            )
        """)
        await con.commit()
    except Exception:
        await con.rollback()
        raise


@app.get('/api/admin/promocodes')
async def admin_promocodes(user=Depends(authorized_user)):
    require_admin(user)
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        await ensure_promocode_schema(con)
        cur = await con.execute('SELECT id,code,case_id,max_uses,uses,active,created_at FROM app_case_promo_codes ORDER BY id DESC')
        rows = await cur.fetchall()
    return {'promocodes': [{'id':r[0],'code':r[1],'case_id':r[2],'max_uses':r[3],'uses':r[4],'active':bool(r[5]),'created_at':r[6]} for r in rows]}


@app.post('/api/admin/promocodes')
async def admin_create_promocode(payload: dict, user=Depends(authorized_user)):
    require_admin(user)
    code = str(payload.get('code', '') or '').strip().upper()[:64]
    case_id = str(payload.get('case_id', '') or '').strip()

    # Number(null) in JS becomes NaN and JSON.stringify(NaN) becomes null.
    # Never let that reach int() and turn a bad form submission into HTTP 500.
    raw_max_uses = payload.get('max_uses', 1)
    try:
        if raw_max_uses is None or str(raw_max_uses).strip() == '':
            raise ValueError
        max_uses = int(raw_max_uses)
    except (TypeError, ValueError):
        raise HTTPException(400, 'Количество активаций должно быть целым числом от 1 до 1 000 000')

    if not code or not re.fullmatch(r'[A-Z0-9_-]{3,64}', code):
        raise HTTPException(400, 'Промокод: только A-Z, 0-9, _ и -; длина 3–64')
    if not case_id:
        raise HTTPException(400, 'Выбери кейс для промокода')
    if case_id != PROMO_FREE_CASE['id'] and not any(c['id'] == case_id for c in CASES):
        raise HTTPException(400, 'Выбранный кейс не найден')
    if max_uses < 1 or max_uses > 1000000:
        raise HTTPException(400, 'Количество активаций должно быть от 1 до 1 000 000')

    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        await ensure_promocode_schema(con)
        cur = None
        try:
            cur = await con.execute(
                'INSERT INTO app_case_promo_codes(code,case_id,max_uses) VALUES(?,?,?)',
                (code, case_id, max_uses)
            )
            await con.commit()
        except aiosqlite.IntegrityError:
            await con.rollback()
            raise HTTPException(409, 'Такой промокод уже существует')
        except Exception as exc:
            await con.rollback()
            # Do not hide unexpected DB errors as a generic 500.
            raise HTTPException(500, f'Не удалось создать промокод: {exc}')
    return {'ok': True, 'id': cur.lastrowid, 'code': code, 'case_id': case_id, 'max_uses': max_uses}


@app.patch('/api/admin/promocodes/{promo_id}')
async def admin_update_promocode(promo_id:int, payload:dict, user=Depends(authorized_user)):
    require_admin(user)
    active = 1 if payload.get('active', True) else 0
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        await con.execute('UPDATE app_case_promo_codes SET active=? WHERE id=?', (active,promo_id)); await con.commit()
    return {'ok': True}


@app.delete('/api/admin/tasks/{task_id}')
async def admin_delete_task(task_id:int, user=Depends(authorized_user)):
    require_admin(user)
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        await con.execute('BEGIN IMMEDIATE')
        cur=await con.execute('SELECT id FROM app_tasks WHERE id=?',(task_id,))
        if not await cur.fetchone():
            await con.rollback(); raise HTTPException(404,'Задание не найдено')
        # Remove dependent task records explicitly; SQLite foreign keys are not
        # consistently enabled by older deployments.
        for table, col in [('task_claims','task_id'),('task_submissions','task_id'),('daily_username_claims','task_id')]:
            try: await con.execute(f'DELETE FROM {table} WHERE {col}=?',(task_id,))
            except Exception: pass
        await con.execute('DELETE FROM app_tasks WHERE id=?',(task_id,))
        await con.commit()
    return {'ok':True,'deleted_id':task_id}


@app.delete('/api/admin/promocodes/{promo_id}')
async def admin_delete_promocode(promo_id:int, user=Depends(authorized_user)):
    require_admin(user)
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        await con.execute('BEGIN IMMEDIATE')
        cur=await con.execute('SELECT id FROM app_case_promo_codes WHERE id=?',(promo_id,))
        if not await cur.fetchone():
            await con.rollback(); raise HTTPException(404,'Промокод не найден')
        try: await con.execute('DELETE FROM app_case_promo_redemptions WHERE promo_id=?',(promo_id,))
        except Exception: pass
        await con.execute('DELETE FROM app_case_promo_codes WHERE id=?',(promo_id,))
        await con.commit()
    return {'ok':True,'deleted_id':promo_id}


@app.get('/api/tasks/{task_id}/channel-photo')
async def task_channel_photo(task_id:int):
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        await ensure_task_schema(con)
        cur=await con.execute('SELECT channel_photo_url FROM app_tasks WHERE id=? AND active=1',(task_id,))
        row=await cur.fetchone()
    file_id=str(row[0] or '') if row else ''
    if not file_id:
        raise HTTPException(404,'Аватар канала не найден')
    if file_id.startswith('/static/task-avatars/'):
        local_path = (WEB_DIR / file_id.removeprefix('/static/')).resolve()
        avatar_root = (WEB_DIR / 'task-avatars').resolve()
        if avatar_root not in local_path.parents or not local_path.is_file():
            raise HTTPException(404, 'Файл аватарки задания не найден')
        return FileResponse(local_path)
    if not BOT_TOKEN:
        raise HTTPException(404,'Аватар канала не найден')
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=12)) as session:
            async with session.get(f'https://api.telegram.org/bot{BOT_TOKEN}/getFile',params={'file_id':file_id}) as resp:
                data=await resp.json(content_type=None)
            if not data.get('ok'):
                raise HTTPException(502,'Telegram не вернул аватар канала')
            file_path=(data.get('result') or {}).get('file_path')
            if not file_path:
                raise HTTPException(404,'Файл аватара не найден')
            async with session.get(f'https://api.telegram.org/file/bot{BOT_TOKEN}/{file_path}') as resp:
                if resp.status != 200:
                    raise HTTPException(502,'Не удалось загрузить аватар канала')
                body=await resp.read()
                content_type=resp.headers.get('Content-Type','image/jpeg')
        return Response(content=body,media_type=content_type,headers={'Cache-Control':'public, max-age=3600'})
    except HTTPException:
        raise
    except Exception as exc:
        print(f'[JAKONI] task channel photo proxy failed: {type(exc).__name__}: {exc}')
        raise HTTPException(502,'Не удалось загрузить аватар канала')


@app.get('/api/admin/task-submissions')
async def admin_task_submissions(limit:int=10,offset:int=0,user=Depends(authorized_user)):
    require_admin(user)
    limit=max(1,min(int(limit or 10),10)); offset=max(0,min(int(offset or 0),100000000))
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        await ensure_task_schema(con)
        cur=await con.execute("SELECT COUNT(*) FROM task_submissions WHERE status='pending'")
        total=int((await cur.fetchone())[0] or 0)
        cur=await con.execute("""SELECT s.id,s.user_id,s.task_id,t.title,s.submitted_at,
            COALESCE(NULLIF(p.display_name,''),NULLIF(p.username,''),'Игрок')
            FROM task_submissions s JOIN app_tasks t ON t.id=s.task_id
            LEFT JOIN app_user_profiles p ON p.user_id=s.user_id
            WHERE s.status='pending' ORDER BY s.submitted_at ASC LIMIT ? OFFSET ?""",(limit,offset))
        rows=await cur.fetchall()
    return {'items':[{'id':r[0],'user_id':r[1],'task_id':r[2],'title':r[3],'submitted_at':r[4],'name':r[5]} for r in rows],'total':total,'limit':limit,'offset':offset,'has_more':offset+len(rows)<total}


@app.post('/api/admin/task-submissions/{submission_id}')
async def admin_review_task_submission(submission_id:int,payload:dict,user=Depends(authorized_user)):
    require_admin(user)
    action=str(payload.get('action','')).lower()
    if action not in ('approve','reject'):
        raise HTTPException(400,'Неизвестное действие')
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        await ensure_task_schema(con)
        await con.execute('BEGIN IMMEDIATE')
        try:
            cur=await con.execute("SELECT user_id,task_id,status FROM task_submissions WHERE id=?",(submission_id,))
            row=await cur.fetchone()
            if not row or row[2] != 'pending':
                await con.rollback(); raise HTTPException(404,'Заявка уже обработана или не найдена')
            uid,task_id=int(row[0]),int(row[1])
            if action=='approve':
                cur=await con.execute('SELECT reward_cents FROM app_tasks WHERE id=?',(task_id,))
                task=await cur.fetchone()
                if not task:
                    await con.rollback(); raise HTTPException(404,'Задание не найдено')
                cur=await con.execute('SELECT 1 FROM task_claims WHERE user_id=? AND task_id=?',(uid,task_id))
                already_claimed=bool(await cur.fetchone())
                if not already_claimed:
                    reward=int(task[0] or 0)
                    await con.execute('INSERT INTO task_claims(user_id,task_id) VALUES(?,?)',(uid,task_id))
                    balance_cur=await con.execute('UPDATE users SET balance_cents=balance_cents+?,total_earned_cents=total_earned_cents+? WHERE user_id=?',(reward,reward,uid))
                    if balance_cur.rowcount != 1:
                        raise RuntimeError(f'User row {uid} not found while approving task vote')
                    await con.execute('INSERT INTO ledger(user_id,amount_cents,reason) VALUES(?,?,?)',(uid,reward,f'Награда за проверенное задание #{task_id}'))
                status='approved'
            else:
                status='rejected'
            await con.execute('UPDATE task_submissions SET status=?,reviewed_at=? WHERE id=?',(status,time.time(),submission_id))
            await con.commit()
        except HTTPException:
            raise
        except Exception as exc:
            await con.rollback(); print(f'[JAKONI] task review failed: {type(exc).__name__}: {exc}')
            raise HTTPException(500,'Не удалось обработать заявку')
    return {'ok':True,'status':status}


@app.get('/api/admin/tasks')
async def admin_tasks(user=Depends(authorized_user)):
    require_admin(user)
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        await ensure_task_schema(con)
        cur=await con.execute("""SELECT t.id,t.title,t.description,t.reward_cents,t.active,COALESCE(t.task_type,'manual'),t.channel_username,COALESCE(t.task_link,''),COALESCE(t.channel_photo_url,''),COALESCE(t.concu_giveaway_code,''), (SELECT COUNT(*) FROM task_claims c WHERE c.task_id=t.id) FROM app_tasks t ORDER BY t.id DESC""")
        rows=await cur.fetchall()
    return {'tasks':[{'id':r[0],'title':r[1],'description':r[2],'reward_cents':r[3],'active':bool(r[4]),'task_type':r[5],'channel_username':r[6],'task_link':r[7],'channel_photo_url':r[8],'concu_giveaway_code':r[9],'participants':int(r[10] or 0)} for r in rows]}



@app.post('/api/admin/tasks/{task_id}/participants')
async def admin_add_task_giveaway_participant(task_id:int,payload:dict,user=Depends(authorized_user)):
    require_admin(user)
    try:
        uid=int(payload.get('telegram_id',0) or 0)
    except (TypeError,ValueError):
        raise HTTPException(400,'Некорректный Telegram ID')
    if uid<=0:
        raise HTTPException(400,'Укажи Telegram ID участника')
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        await ensure_task_schema(con)
        await con.commit()
        await con.execute('BEGIN IMMEDIATE')
        cur=await con.execute('SELECT task_type,active FROM app_tasks WHERE id=?',(task_id,))
        task=await cur.fetchone()
        if not task or str(task[0] or '') not in ('giveaway','concu_giveaway'):
            await con.rollback()
            raise HTTPException(404,'Розыгрыш-задание не найден')
        if not int(task[1] or 0):
            await con.rollback()
            raise HTTPException(409,'Розыгрыш-задание уже завершено')
        cur=await con.execute('SELECT 1 FROM users WHERE user_id=?',(uid,))
        if not await cur.fetchone():
            await con.rollback()
            raise HTTPException(404,'Пользователь не найден')
        cur=await con.execute('INSERT OR IGNORE INTO task_claims(user_id,task_id) VALUES(?,?)',(uid,task_id))
        if cur.rowcount!=1:
            await con.rollback()
            raise HTTPException(409,'Пользователь уже участвует в этом розыгрыше')
        await con.commit()
    return {'ok':True,'task_id':task_id,'telegram_id':uid}


@app.get('/api/admin/tasks/{task_id}/participants')
async def admin_giveaway_participants(task_id:int,user=Depends(authorized_user)):
    require_admin(user)
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        cur=await con.execute("SELECT task_type FROM app_tasks WHERE id=?",(task_id,))
        row=await cur.fetchone()
        if not row or row[0] not in ('giveaway','concu_giveaway'):
            raise HTTPException(404,'Розыгрыш не найден')
        cur=await con.execute('SELECT user_id,claimed_at FROM task_claims WHERE task_id=? ORDER BY claimed_at',(task_id,))
        rows=await cur.fetchall()
    return {'participants':[{'user_id':int(r[0]),'joined_at':r[1]} for r in rows]}



async def notify_opted_in_users_about_task(title, description, reward_cents):
    if not BOT_TOKEN:
        return
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        cur=await con.execute("""SELECT user_id FROM user_settings
            WHERE telegram_notifications=1""")
        recipients=[int(r[0]) for r in await cur.fetchall()]
    safe_title=html.escape(str(title)[:120])
    safe_desc=html.escape(str(description or '')[:350])
    body=f"🔔 <b>НОВОЕ ЗАДАНИЕ JAKONI</b>\n\n<b>{safe_title}</b>"
    if safe_desc: body += f"\n{safe_desc}"
    if reward_cents: body += f"\n\n🎁 Награда: <b>{reward_cents/100:.2f} 🌑</b>"
    body += "\n\nОткрой JAKONI UP и забери награду!"
    sent=0
    for uid in recipients[:3000]:
        try:
            await telegram_bot_api('sendMessage',{'chat_id':uid,'text':body,'parse_mode':'HTML'})
            sent+=1
        except Exception as exc:
            print(f'[JAKONI] task notification failed for {uid}: {type(exc).__name__}')
    print(f'[JAKONI] task notifications sent: {sent}/{len(recipients)}')


@app.post('/api/admin/tasks')
async def admin_create_task(payload:dict,user=Depends(authorized_user)):
    require_admin(user)
    title=str(payload.get('title','')).strip()[:120]
    description=str(payload.get('description','')).strip()[:500]
    try:
        reward=int(payload.get('reward_cents',0) or 0)
    except (TypeError,ValueError,OverflowError):
        raise HTTPException(400,'Укажи корректную награду')
    task_type=str(payload.get('task_type','manual'))
    channel=str(payload.get('channel_username','')).strip().lstrip('@')
    task_link=str(payload.get('task_link','')).strip()[:500]
    concu_code=str(payload.get('concu_giveaway_code','')).strip()[:64]
    if task_type == 'concu_giveaway' and (not concu_code or not re.fullmatch(r'[A-Za-z0-9_-]{3,64}',concu_code)):
        raise HTTPException(400,'Укажи индивидуальный код розыгрыша ConcuBot (3–64 символа)')
    if task_type == 'concu_giveaway' and not task_link:
        raise HTTPException(400,'Укажи ссылку на розыгрыш ConcuBot')
    if task_type == 'telegram_subscription' and task_link and not re.fullmatch(r'https://t\.me/(?:\+[A-Za-z0-9_-]+|[A-Za-z0-9_]{5,32}(?:\?[^\s]*)?)', task_link):
        raise HTTPException(400,'Ссылка спонсора должна быть вида https://t.me/...')
    if task_type not in ('manual','telegram_subscription','telegram_vote','telegram_boost','giveaway','concu_giveaway'):
        raise HTTPException(400,'Неизвестный тип задания')
    if task_type in ('telegram_subscription','telegram_vote','telegram_boost') and not channel:
        raise HTTPException(400,'Для задания укажи @username канала')
    if not title or reward < (0 if task_type == 'giveaway' else 1) or reward>100000000:
        raise HTTPException(400,'Укажи название и корректную награду')
    channel_photo=''
    # Optional administrator-supplied task/channel avatar (PNG/JPG), stored locally.
    image_data = str(payload.get('channel_photo_base64') or payload.get('image_base64') or '').strip()
    if image_data:
        try:
            header, encoded = image_data.split(',', 1)
            raw = base64.b64decode(encoded, validate=True)
        except Exception:
            raise HTTPException(400, 'Некорректная картинка задания')
        is_png = raw.startswith(b'\x89PNG\r\n\x1a\n')
        is_jpeg = raw.startswith(b'\xff\xd8\xff')
        if not (is_png or is_jpeg):
            raise HTTPException(400, 'Для аватарки задания подходят только PNG и JPG')
        if len(raw) > 3 * 1024 * 1024:
            raise HTTPException(400, 'Картинка задания должна быть до 3 МБ')
        import uuid
        task_image_dir = WEB_DIR / 'task-avatars'
        task_image_dir.mkdir(parents=True, exist_ok=True)
        ext = 'png' if is_png else 'jpg'
        filename = f'task_{uuid.uuid4().hex[:12]}.{ext}'
        (task_image_dir / filename).write_bytes(raw)
        channel_photo = '/static/task-avatars/' + filename
    if not channel_photo and task_type in ('telegram_subscription','telegram_vote','telegram_boost') and BOT_TOKEN:
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=8)) as session:
                async with session.get(f'https://api.telegram.org/bot{BOT_TOKEN}/getChat',params={'chat_id':(int(channel) if channel.lstrip('-').isdigit() else '@'+channel.lstrip('@'))}) as resp:
                    chat_data=await resp.json(content_type=None)
            photo=(chat_data.get('result') or {}).get('photo') or {}
            file_id=photo.get('big_file_id') or photo.get('small_file_id')
            if file_id:
                async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=8)) as session:
                    async with session.get(f'https://api.telegram.org/bot{BOT_TOKEN}/getFile',params={'file_id':file_id}) as resp:
                        file_data=await resp.json(content_type=None)
                file_path=(file_data.get('result') or {}).get('file_path')
                if file_path: channel_photo=str(file_id)
        except Exception as exc:
            print(f'[JAKONI] channel photo lookup failed: {type(exc).__name__}: {exc}')
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        await ensure_task_schema(con)
        cur=await con.execute('INSERT INTO app_tasks(title,description,reward_cents,active,task_type,channel_username,task_link,channel_photo_url,concu_giveaway_code) VALUES(?,?,?,1,?,?,?,?,?)',(title,description,reward,task_type,channel,task_link,channel_photo,concu_code))
        task_id=cur.lastrowid
        await con.commit()
    asyncio.create_task(notify_opted_in_users_about_task(title,description,reward))
    return {'ok':True,'id':task_id,'channel_photo_url':channel_photo}


@app.patch('/api/admin/tasks/{task_id}')
async def admin_update_task(task_id:int,payload:dict,user=Depends(authorized_user)):
    require_admin(user)
    active=1 if payload.get('active',True) else 0
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        await con.execute('UPDATE app_tasks SET active=? WHERE id=?',(active,task_id)); await con.commit()
    return {'ok':True}


@app.get('/api/race/skin-catalog')
async def race_skin_catalog(user=Depends(authorized_user)):
    # Only administrators need the prize picker; ordinary users see prizes in the leaderboard.
    require_admin(user)
    global _upgrade_population_task
    if _upgrade_population_task is not None and not _upgrade_population_task.done():
        try:
            await asyncio.wait_for(asyncio.shield(_upgrade_population_task), timeout=120)
        except Exception as exc:
            print(f'[JAKONI] waiting for upgrade catalog failed: {type(exc).__name__}: {exc}')

    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        await con.execute("""CREATE TABLE IF NOT EXISTS race_skin_catalog (
            market_hash_name TEXT PRIMARY KEY,
            display_name TEXT NOT NULL,
            image_url TEXT NOT NULL DEFAULT ''
        )""")
        cur = await con.execute("""SELECT COUNT(*) FROM race_skin_catalog
            WHERE TRIM(image_url)<>'' AND TRIM(display_name)<>''""")
        cached_count = int((await cur.fetchone())[0] or 0)
        if cached_count != 250:
            # Rebuild older/incomplete caches. Select across the full 200..20000 RUB interval.
            cur = await con.execute("""SELECT market_hash_name,display_name,image_url,price_cents
                FROM upgrade_catalog
                WHERE market_hash_name NOT LIKE 'DOTA2::%'
                  AND price_cents BETWEEN 20000 AND 2000000
                  AND TRIM(COALESCE(display_name,''))<>''
                ORDER BY price_cents ASC, display_name COLLATE NOCASE ASC""")
            candidates = await cur.fetchall()
            if len(candidates) < 250:
                await con.rollback()
                raise HTTPException(503, f'Для реферальной гонки нужно 250 скинов от 200 до 20000 ₽. В каталоге найдено {len(candidates)}.')
            if len(candidates) > 250:
                indices = [round(i * (len(candidates)-1) / 249) for i in range(250)]
                candidates = [candidates[i] for i in indices]
            prepared = []
            image_map = await load_image_catalog()
            for market_name, display_name, image_url, price_cents in candidates:
                image = str(image_url or '').strip()
                if not image:
                    image = image_map.get(normalize_item_name(market_name), '') or image_map.get(normalize_item_name(display_name), '')
                # The image proxy resolves and caches artwork on demand. Do not
                # block the prize picker while serially requesting 150 images.
                if not image or not image.startswith('/static/'):
                    image = '/api/skin-image?name=' + quote(str(market_name), safe='')
                image = '/api/skin-image?name=' + quote(str(market_name), safe='')
                prepared.append((market_name, display_name, image))
            await con.execute('DELETE FROM race_skin_catalog')
            await con.executemany('INSERT OR REPLACE INTO race_skin_catalog(market_hash_name,display_name,image_url) VALUES(?,?,?)', prepared)
            await con.commit()
        cur = await con.execute("""SELECT market_hash_name,display_name,image_url
            FROM race_skin_catalog
            WHERE TRIM(image_url)<>'' AND TRIM(display_name)<>''
            ORDER BY display_name COLLATE NOCASE LIMIT 250""")
        rows = await cur.fetchall()
    if len(rows) != 250:
        raise HTTPException(503, f'В каталоге реферальной гонки должно быть 250 скинов, сейчас доступно {len(rows)}')
    return {'skins':[{'id':r[0],'name':r[1],'image':r[2]} for r in rows], 'count':250, 'min_price_rub':200, 'max_price_rub':20000}


@app.post('/api/admin/race/timer/start')
async def admin_start_race_timer(payload: dict = None, user=Depends(authorized_user)):
    require_admin(user)
    payload = payload or {}
    try:
        days = int(payload.get('days', 7) or 0)
        hours = int(payload.get('hours', 0) or 0)
        minutes = int(payload.get('minutes', 0) or 0)
    except (TypeError, ValueError, OverflowError):
        raise HTTPException(400, 'Укажи корректную продолжительность гонки')
    if days < 0 or hours < 0 or hours > 23 or minutes < 0 or minutes > 59:
        raise HTTPException(400, 'Дни должны быть неотрицательными, часы 0–23, минуты 0–59')
    duration = days * 86400 + hours * 3600 + minutes * 60
    if duration < 60 or duration > 365 * 86400:
        raise HTTPException(400, 'Продолжительность гонки должна быть от 1 минуты до 365 дней')
    now = time.time(); end = now + duration
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        await con.execute('UPDATE race_settings SET started_at=?,ends_at=?,active=1 WHERE id=1', (now, end))
        await con.execute('DELETE FROM race_participants')
        await con.commit()
    return {'ok': True, 'started_at': now, 'ends_at': end, 'duration_seconds': duration}


@app.post('/api/admin/race/timer/stop')
async def admin_stop_race_timer(user=Depends(authorized_user)):
    require_admin(user)
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        await con.execute('UPDATE race_settings SET active=0,ends_at=? WHERE id=1',(time.time(),)); await con.commit()
    return {'ok':True}


@app.put('/api/admin/race-prizes')
async def admin_race_prizes(payload:dict,user=Depends(authorized_user)):
    require_admin(user)
    prizes=payload.get('prizes',[])
    if not isinstance(prizes,list) or len(prizes) != 10 or any(not isinstance(row,dict) for row in prizes):
        raise HTTPException(400,'Нужно передать призы для всех 10 мест')
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        await con.execute('BEGIN IMMEDIATE')
        for row in prizes:
            try:
                place=int(row.get('place',0)); reward=int(row.get('reward_cents',0))
            except (TypeError,ValueError,OverflowError):
                await con.rollback()
                raise HTTPException(400,'Некорректный номер места или размер приза')
            prize_type=str(row.get('prize_type','coins')).lower()
            skin_name=str(row.get('skin_name','')).strip()[:160]
            if not 1<=place<=10 or reward<0 or reward>100000000 or prize_type not in ('coins','skin'):
                await con.rollback(); raise HTTPException(400,'Некорректный приз')
            skin_image = ''
            if prize_type=='skin':
                cur = await con.execute('SELECT display_name,image_url FROM race_skin_catalog WHERE display_name=? OR market_hash_name=? LIMIT 1',(skin_name,skin_name))
                skin_row = await cur.fetchone()
                if not skin_row:
                    await con.rollback(); raise HTTPException(400,f'Выбери скин из каталога для {place} места')
                skin_name, skin_image = skin_row[0], skin_row[1]
            await con.execute("INSERT INTO race_prizes(place,reward_cents,prize_type,skin_name,skin_image_url) VALUES(?,?,?,?,?) ON CONFLICT(place) DO UPDATE SET reward_cents=excluded.reward_cents,prize_type=excluded.prize_type,skin_name=excluded.skin_name,skin_image_url=excluded.skin_image_url",(place,reward,prize_type,skin_name,skin_image))
        await con.commit()
        cur = await con.execute('SELECT place,reward_cents,prize_type,skin_name,skin_image_url FROM race_prizes ORDER BY place')
        saved_rows = await cur.fetchall()
    return {'ok':True,'prizes':[{'place':int(r[0]),'reward_cents':int(r[1] or 0),'prize_type':r[2] or 'coins','skin_name':r[3] or '', 'skin_image_url':r[4] or ''} for r in saved_rows]}


# =========================================================
# ADMIN BROADCAST CENTER
# =========================================================

BROADCAST_DIR = WEB_DIR / 'broadcasts'
BROADCAST_DIR.mkdir(parents=True, exist_ok=True)
_broadcast_jobs = {}


def _broadcast_keyboard(buttons):
    rows = []
    row_map = {}
    for index, item in enumerate(buttons):
        label = str(item.get('text', '')).strip()[:64]
        url = str(item.get('url', '')).strip()
        kind = str(item.get('type', 'url')).strip().lower()
        if not label or not re.match(r'^https://[^\s]+$', url, re.I):
            raise HTTPException(400, 'Каждая кнопка должна содержать название и HTTPS-ссылку')
        if kind == 'web_app':
            button = {'text': label, 'web_app': {'url': url}}
        elif kind in ('url', ''):
            button = {'text': label, 'url': url}
        else:
            raise HTTPException(400, 'Неизвестный тип кнопки рассылки')
        row_no = max(0, min(19, int(item.get('row', index) or 0)))
        row_map.setdefault(row_no, []).append(button)
    for row_no in sorted(row_map):
        rows.append(row_map[row_no])
    if sum(len(row) for row in rows) > 20:
        raise HTTPException(400, 'Можно добавить не более 20 кнопок')
    if any(len(row) > 8 for row in rows):
        raise HTTPException(400, 'В одном ряду можно разместить не более 8 кнопок')
    return {'inline_keyboard': rows} if rows else None


async def _telegram_send_broadcast(chat_id, campaign, test=False, session=None):
    if not BOT_TOKEN:
        raise RuntimeError('На сервере не настроен BOT_TOKEN')
    buttons = json.loads(campaign['buttons_json'] or '[]')
    markup = _broadcast_keyboard(buttons) if buttons else None
    base = f'https://api.telegram.org/bot{BOT_TOKEN}/'
    timeout = aiohttp.ClientTimeout(total=90)
    if session is None:
        async with aiohttp.ClientSession(timeout=timeout) as own_session:
            return await _telegram_send_broadcast(chat_id, campaign, test=test, session=own_session)
    media_type = campaign['media_type']
    media_path = campaign['media_path']
    text = campaign['message_text']
    source_chat_id = campaign.get('source_chat_id')
    source_message_id = campaign.get('source_message_id')
    if source_chat_id and source_message_id:
        payload = {'chat_id': int(chat_id), 'from_chat_id': int(source_chat_id), 'message_id': int(source_message_id)}
        async with session.post(base + 'copyMessage', json=payload) as resp:
            data = await resp.json(content_type=None)
        if not data.get('ok'):
            raise RuntimeError(str(data.get('description', 'Telegram copyMessage error'))[:300])
        return data
    if media_type == 'sticker' and media_path:
        payload = {'chat_id':chat_id,'sticker':media_path}
        if markup and not text: payload['reply_markup'] = markup
        async with session.post(base+'sendSticker', json=payload) as resp:
            data = await resp.json(content_type=None)
        if not data.get('ok'):
            raise RuntimeError(str(data.get('description', 'Telegram sticker error'))[:300])
        if text:
            text_payload = {'chat_id':chat_id,'text':text,'parse_mode':'HTML','disable_web_page_preview':True}
            if markup: text_payload['reply_markup'] = markup
            async with session.post(base+'sendMessage', json=text_payload) as resp:
                text_data = await resp.json(content_type=None)
            if not text_data.get('ok'):
                raise RuntimeError(str(text_data.get('description', 'Telegram message error'))[:300])
        return data
    if media_type and media_path and Path(media_path).is_file():
        method = {'photo':'sendPhoto','video':'sendVideo','animation':'sendAnimation'}.get(media_type)
        if not method:
            raise RuntimeError('Неизвестный тип вложения')
        caption = text if len(text) <= 1024 else ''
        form = aiohttp.FormData()
        form.add_field('chat_id', str(chat_id))
        form.add_field('caption', caption)
        form.add_field('parse_mode', 'HTML')
        if markup:
            form.add_field('reply_markup', json.dumps(markup, ensure_ascii=False))
        with open(media_path, 'rb') as media_file:
            form.add_field({'photo':'photo','video':'video','animation':'animation'}[media_type], media_file, filename=Path(media_path).name, content_type=mimetypes.guess_type(media_path)[0] or 'application/octet-stream')
            async with session.post(base + method, data=form) as resp:
                data = await resp.json(content_type=None)
        if not data.get('ok'):
            raise RuntimeError(str(data.get('description', 'Telegram API error'))[:300])
        if text and not caption:
            payload = {'chat_id':chat_id,'text':text,'parse_mode':'HTML','disable_web_page_preview':True}
            if markup: payload['reply_markup'] = markup
            async with session.post(base+'sendMessage', json=payload) as resp:
                data = await resp.json(content_type=None)
            if not data.get('ok'):
                raise RuntimeError(str(data.get('description', 'Telegram API error'))[:300])
    else:
        payload = {'chat_id':chat_id,'text':text,'parse_mode':'HTML','disable_web_page_preview':True}
        if markup: payload['reply_markup'] = markup
        async with session.post(base+'sendMessage', json=payload) as resp:
            data = await resp.json(content_type=None)
        if not data.get('ok'):
            raise RuntimeError(str(data.get('description', 'Telegram API error'))[:300])

async def _run_broadcast(broadcast_id):
    """Bounded parallel Telegram sender. Reuses one HTTP session and checkpoints each recipient."""
    try:
        async with aiosqlite.connect(DB_PATH, timeout=30) as con:
            con.row_factory = aiosqlite.Row
            cur = await con.execute('SELECT * FROM app_broadcasts WHERE id=?', (broadcast_id,))
            campaign_row = await cur.fetchone()
            if not campaign_row:
                return
            campaign = dict(campaign_row)
        connector = aiohttp.TCPConnector(limit=12, limit_per_host=12, ttl_dns_cache=300)
        timeout = aiohttp.ClientTimeout(total=90, connect=15, sock_read=60)
        semaphore = asyncio.Semaphore(8)
        pace_lock = asyncio.Lock()
        next_send_at = 0.0
        async with aiohttp.ClientSession(timeout=timeout, connector=connector) as session:
            async def worker(rec):
                nonlocal next_send_at
                async with semaphore:
                    status, error = 'sent', ''
                    for attempt in range(4):
                        async with pace_lock:
                            delay = next_send_at - asyncio.get_running_loop().time()
                            if delay > 0:
                                await asyncio.sleep(delay)
                            next_send_at = asyncio.get_running_loop().time() + 0.05
                        try:
                            await _telegram_send_broadcast(int(rec['user_id']), campaign, session=session)
                            status, error = 'sent', ''
                            break
                        except Exception as exc:
                            error = str(exc)[:300]
                            retry_match = re.search(r'retry after\s+(\d+)', error, re.I)
                            if retry_match and attempt < 3:
                                await asyncio.sleep(max(1, min(int(retry_match.group(1)), 30)))
                                continue
                            status = 'failed'
                            print(f'[JAKONI_BROADCAST] recipient send failed campaign={broadcast_id} user={rec["user_id"]}: {type(exc).__name__}: {error}')
                            break
                    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
                        await con.execute('UPDATE app_broadcast_recipients SET status=?,error=?,sent_at=CURRENT_TIMESTAMP WHERE id=? AND status=\'pending\'', (status,error,rec['id']))
                        if status == 'sent':
                            await con.execute('UPDATE app_broadcasts SET sent=sent+1 WHERE id=?', (broadcast_id,))
                        else:
                            await con.execute('UPDATE app_broadcasts SET failed=failed+1 WHERE id=?', (broadcast_id,))
                        await con.commit()
            # Fetch and process a small page at a time. Use id > last_id rather
            # than OFFSET because each completed row stops being pending.
            last_id = 0
            while True:
                async with aiosqlite.connect(DB_PATH, timeout=30) as con:
                    # The worker accesses recipients by column name. Without
                    # Row factory sqlite returns tuples, causing the first
                    # batch to crash before a single Telegram request is sent.
                    con.row_factory = aiosqlite.Row
                    cur = await con.execute(
                        "SELECT id,user_id FROM app_broadcast_recipients "
                        "WHERE broadcast_id=? AND status='pending' AND id>? ORDER BY id LIMIT 100",
                        (broadcast_id, last_id)
                    )
                    recipients = await cur.fetchall()
                if not recipients:
                    break
                last_id = int(recipients[-1]['id'])
                await asyncio.gather(*(worker(r) for r in recipients))
        async with aiosqlite.connect(DB_PATH, timeout=30) as con:
            await con.execute("UPDATE app_broadcasts SET status='completed',finished_at=CURRENT_TIMESTAMP WHERE id=?", (broadcast_id,))
            await con.commit()
    except Exception as exc:
        print(f'[JAKONI] broadcast {broadcast_id} paused: {type(exc).__name__}: {exc}')
        async with aiosqlite.connect(DB_PATH, timeout=30) as con:
            await con.execute("UPDATE app_broadcasts SET status='paused' WHERE id=?", (broadcast_id,))
            await con.commit()
    finally:
        _broadcast_jobs.pop(broadcast_id, None)


@app.get('/api/admin/broadcasts')
async def admin_list_broadcasts(user=Depends(authorized_user)):
    require_admin(user)
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        con.row_factory = aiosqlite.Row
        cur = await con.execute('SELECT id,title,target,status,total,sent,failed,created_at FROM app_broadcasts ORDER BY id DESC LIMIT 30')
        rows = [dict(r) for r in await cur.fetchall()]
    return {'campaigns':rows}


@app.get('/api/admin/broadcasts/{broadcast_id}/errors')
async def admin_broadcast_errors(broadcast_id:int,user=Depends(authorized_user)):
    """Return Telegram failure reasons so the admin can distinguish blocked bots from API/config errors."""
    require_admin(user)
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        con.row_factory = aiosqlite.Row
        cur = await con.execute('SELECT id,title,status,total,sent,failed FROM app_broadcasts WHERE id=?',(broadcast_id,))
        campaign = await cur.fetchone()
        if not campaign:
            raise HTTPException(404,'Рассылка не найдена')
        cur = await con.execute("""SELECT COALESCE(NULLIF(error,''),'Причина не записана') AS reason, COUNT(*) AS amount
            FROM app_broadcast_recipients
            WHERE broadcast_id=? AND status='failed'
            GROUP BY reason ORDER BY amount DESC LIMIT 10""",(broadcast_id,))
        grouped = [dict(r) for r in await cur.fetchall()]
        cur = await con.execute("""SELECT user_id,error FROM app_broadcast_recipients
            WHERE broadcast_id=? AND status='failed' ORDER BY id DESC LIMIT 8""",(broadcast_id,))
        samples = [dict(r) for r in await cur.fetchall()]
    return {'campaign':dict(campaign),'errors':grouped,'samples':samples}


@app.post('/api/admin/broadcasts')
async def admin_create_broadcast(payload:dict,user=Depends(authorized_user)):
    require_admin(user)
    title = str(payload.get('title','Рассылка')).strip()[:100] or 'Рассылка'
    message = str(payload.get('text','')).strip()
    target = str(payload.get('target','all'))
    media_type = str(payload.get('media_type',''))
    media_data = str(payload.get('media_data',''))
    media_name = str(payload.get('media_name','')).strip()[:160]
    buttons = payload.get('buttons', [])
    if not message: raise HTTPException(400,'Добавь текст сообщения')
    if len(message) > 4096: raise HTTPException(400,'Текст не должен превышать 4096 символов')
    if target not in ('all','active_7d'): raise HTTPException(400,'Неизвестная аудитория')
    if media_type not in ('','photo','video','animation','sticker'): raise HTTPException(400,'Неизвестный тип вложения')
    if not isinstance(buttons,list): raise HTTPException(400,'Некорректные кнопки')
    _broadcast_keyboard(buttons) if buttons else None
    media_path = ''
    if media_type == 'sticker':
        sticker_file_id = media_data.strip()
        if not sticker_file_id or len(sticker_file_id) > 4096:
            raise HTTPException(400,'Укажи корректный Telegram file_id стикера')
        media_path = sticker_file_id
    elif media_data:
        try: raw = base64.b64decode(media_data, validate=True)
        except Exception: raise HTTPException(400,'Не удалось прочитать файл вложения')
        max_size = 10*1024*1024 if media_type=='photo' else 20*1024*1024
        if len(raw) > max_size: raise HTTPException(413,'Файл слишком большой для Telegram')
        ext = Path(media_name).suffix.lower()
        allowed = { 'photo':{'.jpg','.jpeg','.png'}, 'video':{'.mp4'}, 'animation':{'.gif'} }
        if ext not in allowed.get(media_type,set()): raise HTTPException(400,'Формат файла не соответствует типу вложения')
        filename = f'{secrets.token_hex(16)}{ext}'
        media_path = str(BROADCAST_DIR / filename)
        Path(media_path).write_bytes(raw)
    elif media_type:
        raise HTTPException(400,'Выбран тип вложения, но файл не загружен')
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        cur = await con.execute('INSERT INTO app_broadcasts(title,message_text,target,media_type,media_path,media_name,buttons_json) VALUES(?,?,?,?,?,?,?)', (title,message,target,media_type,media_path,media_name,json.dumps(buttons,ensure_ascii=False)))
        await con.commit()
        return {'ok':True,'id':cur.lastrowid}


@app.post('/api/admin/broadcasts/{broadcast_id}/test')
async def admin_test_broadcast(broadcast_id:int,user=Depends(authorized_user)):
    require_admin(user)
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        con.row_factory=aiosqlite.Row
        cur = await con.execute('SELECT * FROM app_broadcasts WHERE id=?', (broadcast_id,))
        row = await cur.fetchone()
    if not row: raise HTTPException(404,'Рассылка не найдена')
    try: await _telegram_send_broadcast(ADMIN_ID, dict(row), test=True)
    except Exception as exc: raise HTTPException(502,f'Не удалось отправить тест: {str(exc)[:250]}')
    return {'ok':True}


@app.post('/api/admin/broadcasts/{broadcast_id}/start')
async def admin_start_broadcast(broadcast_id:int,user=Depends(authorized_user)):
    require_admin(user)
    if not BOT_TOKEN: raise HTTPException(503,'На сервере не настроен BOT_TOKEN')
    if broadcast_id in _broadcast_jobs and not _broadcast_jobs[broadcast_id].done():
        raise HTTPException(409,'Эта рассылка уже выполняется')
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        await con.execute('BEGIN IMMEDIATE')
        cur = await con.execute('SELECT target,status FROM app_broadcasts WHERE id=?', (broadcast_id,))
        row = await cur.fetchone()
        if not row: await con.rollback(); raise HTTPException(404,'Рассылка не найдена')
        if row[1] not in ('draft','paused'): await con.rollback(); raise HTTPException(409,'Эту рассылку нельзя запустить повторно')
        cur = await con.execute('SELECT COUNT(*) FROM app_broadcast_recipients WHERE broadcast_id=?', (broadcast_id,))
        existing = (await cur.fetchone())[0]
        if not existing:
            if row[0]=='active_7d':
                cur = await con.execute('SELECT u.user_id FROM users u JOIN app_presence p ON p.user_id=u.user_id WHERE u.is_active=1 AND p.last_seen>=?', (time.time()-7*86400,))
            else:
                cur = await con.execute('SELECT user_id FROM users')
            ids = [int(r[0]) for r in await cur.fetchall()]
            await con.executemany('INSERT OR IGNORE INTO app_broadcast_recipients(broadcast_id,user_id) VALUES(?,?)', [(broadcast_id,x) for x in ids])
        cur = await con.execute("SELECT COUNT(*) FROM app_broadcast_recipients WHERE broadcast_id=? AND status='pending'", (broadcast_id,))
        total_pending = (await cur.fetchone())[0]
        cur = await con.execute("SELECT COUNT(*) FROM app_broadcast_recipients WHERE broadcast_id=?", (broadcast_id,))
        total = (await cur.fetchone())[0]
        if total == 0: await con.rollback(); raise HTTPException(400,'В выбранной аудитории нет пользователей')
        await con.execute("UPDATE app_broadcasts SET status='sending',total=?,started_at=COALESCE(started_at,CURRENT_TIMESTAMP) WHERE id=?", (total,broadcast_id))
        await con.commit()
    task = asyncio.create_task(_run_broadcast(broadcast_id))
    _broadcast_jobs[broadcast_id] = task
    print(f'[JAKONI_BROADCAST] started campaign={broadcast_id} recipients={total} pending={total_pending}')
    return {'ok':True,'total':total,'pending':total_pending}

# =========================================================
# GLOBAL CRASH — one shared server round for all WebApp users
# =========================================================
async def ensure_crash_schema(con):
    # Crash must be self-contained on older installations too. These tables are
    # normally created during startup, but the API also guarantees their shape.
    await con.execute('''CREATE TABLE IF NOT EXISTS app_user_profiles (
        user_id INTEGER PRIMARY KEY, display_name TEXT NOT NULL DEFAULT '',
        username TEXT NOT NULL DEFAULT '', photo_url TEXT NOT NULL DEFAULT '',
        first_seen_at REAL NOT NULL DEFAULT 0, last_seen_at REAL NOT NULL DEFAULT 0)''')
    await con.execute('''CREATE TABLE IF NOT EXISTS economy_events (
        id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL,
        event_type TEXT NOT NULL, amount_cents INTEGER NOT NULL DEFAULT 0,
        details_json TEXT NOT NULL DEFAULT '{}', created_at REAL NOT NULL)''')
    await con.execute("""CREATE TABLE IF NOT EXISTS crash_rounds (
        id INTEGER PRIMARY KEY AUTOINCREMENT, status TEXT NOT NULL DEFAULT 'betting',
        betting_until REAL NOT NULL, started_at REAL NOT NULL DEFAULT 0,
        crash_at REAL NOT NULL, crash_duration REAL NOT NULL DEFAULT 0,
        server_seed TEXT NOT NULL, seed_hash TEXT NOT NULL, created_at REAL NOT NULL,
        crashed_at REAL NOT NULL DEFAULT 0)""")
    await con.execute("""CREATE TABLE IF NOT EXISTS crash_bets (
        id INTEGER PRIMARY KEY AUTOINCREMENT, round_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
        stake_cents INTEGER NOT NULL, status TEXT NOT NULL DEFAULT 'active',
        cashout_multiplier REAL NOT NULL DEFAULT 0, payout_cents INTEGER NOT NULL DEFAULT 0,
        created_at REAL NOT NULL, cashed_at REAL NOT NULL DEFAULT 0,
        UNIQUE(round_id,user_id))""")
    await con.execute('CREATE INDEX IF NOT EXISTS idx_crash_bets_round ON crash_bets(round_id,status)')
    await con.execute('CREATE INDEX IF NOT EXISTS idx_crash_round_status ON crash_rounds(status,id DESC)')
    cur = await con.execute('PRAGMA table_info(crash_bets)')
    cols = {r[1] for r in await cur.fetchall()}
    migrations = {
        'remaining_stake_cents': 'INTEGER NOT NULL DEFAULT 0',
        'partial_payout_cents': 'INTEGER NOT NULL DEFAULT 0',
        'auto_cashout_multiplier': 'REAL NOT NULL DEFAULT 0',
        'bet_kind': "TEXT NOT NULL DEFAULT 'balance'",
        'inventory_item_id': 'INTEGER NOT NULL DEFAULT 0',
        'item_name': "TEXT NOT NULL DEFAULT ''",
        'item_image': "TEXT NOT NULL DEFAULT ''",
        'payout_item_name': "TEXT NOT NULL DEFAULT ''",
        'payout_item_image': "TEXT NOT NULL DEFAULT ''",
        'payout_item_value_cents': 'INTEGER NOT NULL DEFAULT 0',
        'half_cashout_used': 'INTEGER NOT NULL DEFAULT 0',
    }
    for name, declaration in migrations.items():
        if name not in cols:
            await con.execute(f'ALTER TABLE crash_bets ADD COLUMN {name} {declaration}')
    await con.execute("UPDATE crash_bets SET remaining_stake_cents=stake_cents WHERE remaining_stake_cents=0 AND status='active'")



def _crash_live_multiplier(crash_at, elapsed):
    """Return a bounded Crash multiplier without ever overflowing exp()."""
    try:
        target = float(crash_at or 1.0)
        seconds = max(0.0, float(elapsed or 0.0))
    except (TypeError, ValueError, OverflowError):
        return 1.0
    if not math.isfinite(target) or target < 1.0:
        target = 1.0
    if not math.isfinite(seconds):
        return target
    if target <= 1.0:
        return 1.0
    max_exponent = math.log(target)
    exponent = min(0.12 * seconds, max_exponent)
    return min(target, math.exp(exponent))


async def _crash_advance(con, now=None):
    """Advance the single shared Crash round using server time.

    A round has an 8-second betting window, then runs until its committed
    crash point. This function is called from every state-changing endpoint
    inside the caller's SQLite transaction.
    """
    now = float(now or time.time())
    cur = await con.execute("SELECT id,status,betting_until,started_at,crash_at,crash_duration,server_seed,seed_hash,created_at,crashed_at FROM crash_rounds ORDER BY id DESC LIMIT 1")
    row = await cur.fetchone()

    if not row or (str(row[1]) == 'crashed' and now - float(row[9] or 0) >= 4.0):
        seed = secrets.token_hex(32)
        point = _crash_point_from_seed(seed)
        betting_until = now + 8.0
        duration = max(0.0, __import__('math').log(max(1.0, point)) / 0.12)
        seed_hash = hashlib.sha256(seed.encode('utf-8')).hexdigest()
        cur = await con.execute(
            """INSERT INTO crash_rounds(status,betting_until,started_at,crash_at,crash_duration,
               server_seed,seed_hash,created_at) VALUES('betting',?,0,?,?,?, ?,?)""",
            (betting_until, point, duration, seed, seed_hash, now)
        )
        round_id = int(cur.lastrowid)
        row = (round_id, 'betting', betting_until, 0.0, point, duration, seed, seed_hash, now, 0.0)

    round_id = int(row[0])
    status = str(row[1])
    betting_until = float(row[2] or 0)
    started_at = float(row[3] or 0)
    crash_at = float(row[4] or 1.0)
    duration = float(row[5] or 0)

    if status == 'betting' and now >= betting_until:
        started_at = betting_until
        status = 'running'
        await con.execute(
            "UPDATE crash_rounds SET status='running',started_at=? WHERE id=? AND status='betting'",
            (started_at, round_id)
        )

    if status == 'running':
        elapsed = max(0.0, now - started_at)
        current_multiplier = _crash_live_multiplier(crash_at, elapsed)

        # Automatic cashout is evaluated against the *scheduled server time*
        # at which its target multiplier was crossed, not against the worker's
        # sampled multiplier. A 100 ms worker tick can otherwise jump from below
        # the target to after the crash and incorrectly lose a valid auto-cashout.
        # A target is valid only when it is strictly below the committed crash
        # point; the WebApp never participates in this decision.
        crash_deadline = started_at + max(0.0, duration)
        cur = await con.execute(
            """SELECT user_id,remaining_stake_cents,bet_kind,inventory_item_id,auto_cashout_multiplier
               FROM crash_bets WHERE round_id=? AND status='active'
               AND auto_cashout_multiplier>0""",
            (round_id,)
        )
        auto_rows = await cur.fetchall()
        for bet in auto_rows:
            uid, remaining, kind, inventory_id, auto_mult = bet
            try:
                auto_mult = float(auto_mult or 0)
            except (TypeError, ValueError, OverflowError):
                continue
            if not math.isfinite(auto_mult) or auto_mult < 1.0 or auto_mult >= crash_at:
                continue
            target_elapsed = math.log(auto_mult) / 0.12
            target_at = started_at + target_elapsed
            if now + 1e-9 < target_at or target_at >= crash_deadline:
                continue
            payout = int(int(remaining or 0) * auto_mult)
            cur2 = await con.execute(
                """UPDATE crash_bets SET status='cashed',cashout_multiplier=?,
                   payout_cents=payout_cents+?,remaining_stake_cents=0,cashed_at=?
                   WHERE round_id=? AND user_id=? AND status='active'""",
                (auto_mult, payout, target_at, round_id, int(uid))
            )
            if cur2.rowcount != 1:
                continue
            reward = await _crash_settle_payout(
                con, int(uid), payout, str(kind or 'balance'), round_id, auto_mult, target_at
            )
            if str(kind or 'balance') == 'item' and int(inventory_id or 0):
                await con.execute(
                    "UPDATE user_inventory SET status='consumed' WHERE id=? AND user_id=? AND status='crash_bet'",
                    (int(inventory_id), int(uid))
                )
            await con.execute(
                "INSERT INTO economy_events(user_id,event_type,amount_cents,details_json,created_at) VALUES(?,?,?,?,?)",
                (int(uid), 'crash_auto_cashout', payout,
                 json.dumps({'round_id':round_id,'multiplier':auto_mult,'reward':reward}, ensure_ascii=False), now)
            )

        if now >= started_at + duration or current_multiplier >= crash_at:
            status = 'crashed'
            # Persist the deterministic crossing timestamp. The worker may wake
            # slightly late, but the displayed curve and the result refer to the
            # same server-defined point in time.
            crash_time = started_at + max(0.0, duration)
            await con.execute(
                "UPDATE crash_rounds SET status='crashed',crashed_at=? WHERE id=? AND status='running'",
                (crash_time, round_id)
            )
            # A losing skin stake is consumed; no refund or balance credit.
            cur = await con.execute(
                "SELECT user_id,inventory_item_id,bet_kind FROM crash_bets WHERE round_id=? AND status='active'",
                (round_id,)
            )
            for uid, inventory_id, kind in await cur.fetchall():
                if str(kind or 'balance') == 'item' and int(inventory_id or 0):
                    await con.execute(
                        "UPDATE user_inventory SET status='consumed' WHERE id=? AND user_id=? AND status='crash_bet'",
                        (int(inventory_id), int(uid))
                    )
            await con.execute(
                "UPDATE crash_bets SET status='lost',remaining_stake_cents=0 WHERE round_id=? AND status='active'",
                (round_id,)
            )

    if status == 'betting':
        multiplier = 1.0
    elif status == 'running':
        multiplier = _crash_live_multiplier(crash_at, max(0.0, now - started_at))
    else:
        multiplier = crash_at

    return {
        'id': round_id, 'status': status, 'betting_until': betting_until,
        'started_at': started_at, 'crash_at': crash_at, 'duration': duration,
        'seed_hash': str(row[7] or ''), 'created_at': float(row[8] or now),
        'crashed_at': float(row[9] or 0), 'multiplier': round(multiplier, 2),
        'server_time': now,
    }


# Crash settlement must not depend on clients polling /api/crash/state.
# This worker advances the shared round on server time and settles auto-cashouts
# even when every Telegram WebApp is closed. SQLite BEGIN IMMEDIATE in
# _crash_advance serializes concurrent workers/requests and updates are guarded
# by status='active' to prevent duplicate payouts.
_crash_worker_task = None

async def _crash_background_worker():
    while True:
        try:
            now = time.time()
            async with aiosqlite.connect(DB_PATH, timeout=30) as con:
                await ensure_crash_schema(con)
                await con.commit()
                await con.execute('BEGIN IMMEDIATE')
                await _crash_advance(con, now)
                await con.commit()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            print(f'[JAKONI_CRASH_WORKER] error={type(exc).__name__}: {exc}')
        await asyncio.sleep(0.10)


# =========================================================
# CASE BUILDER — persistent custom cases and complete CS2 item catalogue
# =========================================================
_CASE_BUILDER_CATALOG_CACHE = {}
_CASE_BUILDER_CATALOG_AT = 0.0
_CASE_BUILDER_CATALOG_LOCK = asyncio.Lock()

async def ensure_case_builder_schema():
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        await con.execute("""CREATE TABLE IF NOT EXISTS custom_cases (
            id TEXT PRIMARY KEY, payload TEXT NOT NULL, created_at REAL NOT NULL,
            updated_at REAL NOT NULL)""")
        await con.commit()

async def load_custom_cases():
    """Merge persistent admin-created cases into the existing live case list."""
    await ensure_case_builder_schema()
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        cur = await con.execute("SELECT payload FROM custom_cases ORDER BY created_at ASC")
        rows = await cur.fetchall()
    custom = []
    for (raw,) in rows:
        try:
            item = json.loads(raw)
            if isinstance(item, dict) and item.get('id','').startswith('custom_'):
                custom.append(item)
        except Exception:
            continue
    global CASES
    CASES[:] = [c for c in CASES if not str(c.get('id','')).startswith('custom_')]
    CASES.extend(custom)
    return custom

@app.get('/api/admin/case-builder/catalog')
async def admin_case_builder_catalog(category: str = 'all', q: str = '', limit: int = 250, user=Depends(authorized_user)):
    require_admin(user)
    global _CASE_BUILDER_CATALOG_CACHE, _CASE_BUILDER_CATALOG_AT
    now = time.time()
    if not _CASE_BUILDER_CATALOG_CACHE or now - _CASE_BUILDER_CATALOG_AT > IMAGE_CACHE_TTL:
        async with _CASE_BUILDER_CATALOG_LOCK:
            if not _CASE_BUILDER_CATALOG_CACHE or time.time() - _CASE_BUILDER_CATALOG_AT > IMAGE_CACHE_TTL:
                feeds = {
                    'skins': 'skins.json', 'stickers': 'stickers.json', 'agents': 'agents.json',
                    'knives_gloves': 'skins.json', 'patches': 'patches.json',
                    'collectibles': 'collectibles.json'
                }
                merged = {}
                timeout = aiohttp.ClientTimeout(total=90, connect=12, sock_read=30)
                async with aiohttp.ClientSession(timeout=timeout, headers={'User-Agent':'JAKONI-UP/CaseBuilder'}) as session:
                    for cat, filename in feeds.items():
                        if cat in ('skins','knives_gloves') and filename == 'skins.json' and 'skins' in merged:
                            continue
                        url = f'https://raw.githubusercontent.com/ByMykel/CSGO-API/main/public/api/en/{filename}'
                        try:
                            async with session.get(url) as resp:
                                if resp.status != 200: continue
                                payload = await resp.json(content_type=None)
                            if not isinstance(payload, list): continue
                            for row in payload:
                                if not isinstance(row, dict): continue
                                name = str(row.get('market_hash_name') or row.get('name') or '').strip()
                                image = str(row.get('image') or '').strip()
                                if not name or not image.startswith('https://'): continue
                                rarity = row.get('rarity') or {}
                                if isinstance(rarity, dict): rarity = rarity.get('name','')
                                kind = cat
                                if cat == 'skins':
                                    weapon = row.get('weapon') or {}
                                    wname = str(weapon.get('name') if isinstance(weapon,dict) else weapon)
                                    if 'knife' in wname.lower() or 'glove' in wname.lower(): kind='knives_gloves'
                                    else: kind='skins'
                                merged.setdefault(kind, []).append({
                                    'id':str(row.get('id') or normalize_skin_image_name(name)),
                                    'name':name, 'image':image, 'rarity':str(rarity or ''),
                                    'kind':kind
                                })
                        except Exception as exc:
                            print(f'[CASE_BUILDER_CATALOG] {filename}: {type(exc).__name__}: {exc}')
                for key in ('skins','knives_gloves','stickers','agents','patches','collectibles'):
                    merged.setdefault(key, [])
                _CASE_BUILDER_CATALOG_CACHE = merged
                _CASE_BUILDER_CATALOG_AT = time.time()
                # Populate shared image map so selected agents/stickers resolve
                # identically in case detail, roulette and drop feed.
                for records in merged.values():
                    for row in records:
                        k = normalize_skin_image_name(row['name'])
                        if k: _catalog_images[k] = row['image']
    allowed = {'all':None,'skins':'skins','knives_gloves':'knives_gloves','stickers':'stickers','agents':'agents','patches':'patches','collectibles':'collectibles'}
    selected = allowed.get(category, None)
    records = []
    for key, items in _CASE_BUILDER_CATALOG_CACHE.items():
        if selected and key != selected: continue
        records.extend(items)
    query = normalize_skin_image_name(q)
    if query:
        records = [x for x in records if query in normalize_skin_image_name(x['name'])]
    records.sort(key=lambda x:x['name'].casefold())
    limit = max(1,min(500,int(limit or 250)))
    return {'items':records[:limit], 'total':len(records), 'categories':{k:len(v) for k,v in _CASE_BUILDER_CATALOG_CACHE.items()}}

@app.get('/api/admin/case-builder/cases')
async def admin_case_builder_cases(user=Depends(authorized_user)):
    require_admin(user)
    custom = await load_custom_cases()
    builtins = [dict(c, builtin=True) for c in CASES if not str(c.get('id','')).startswith('custom_')]
    return {'cases':builtins + [dict(c, builtin=False) for c in custom]}

@app.post('/api/admin/case-builder/cases')
async def admin_case_builder_save(payload: dict, user=Depends(authorized_user)):
    require_admin(user)
    await ensure_case_builder_schema()
    case_id = str(payload.get('id') or '').strip()
    if not case_id:
        case_id = 'custom_' + secrets.token_hex(6)
    builtin_ids = {str(c.get('id')) for c in _CASES_BASELINE}
    if case_id not in builtin_ids and not re.fullmatch(r'custom_[a-f0-9]{6,24}',case_id):
        raise HTTPException(400,'Некорректный ID кейса')
    name = re.sub(r'\s+',' ',str(payload.get('name') or '').strip())[:64]
    if not name: raise HTTPException(400,'Укажи название кейса')
    try:
        price = int(payload.get('price_cents',0))
    except Exception: raise HTTPException(400,'Некорректная цена')
    if not 0 <= price <= 100000000: raise HTTPException(400,'Цена вне допустимого диапазона')
    incoming = payload.get('items')
    if not isinstance(incoming,list) or not incoming: raise HTTPException(400,'Добавь хотя бы один предмет')
    items=[]
    for row in incoming[:300]:
        if not isinstance(row,dict): continue
        item_name=str(row.get('name') or '').strip()[:180]
        kind=str(row.get('kind') or 'Other')[:32]
        value=int(row.get('value_cents') or 0)
        if not item_name or value < 0: continue
        # The catalog item ID/name is retained exactly; this is also the resolver key.
        items.append((item_name,kind,value,value))
    if not items: raise HTTPException(400,'Нет корректных предметов')
    cover = str(payload.get('case_image_url') or '').strip()[:1000]
    if cover and not (cover.startswith('https://') or cover.startswith('/static/')):
        raise HTTPException(400,'Обложка должна быть HTTPS-ссылкой или локальным файлом')
    previous = next((c for c in _CASES_BASELINE if c['id']==case_id), {})
    try: display_order = max(1, min(999, int(payload.get('display_order', previous.get('display_order', 999)))))
    except Exception: display_order = int(previous.get('display_order', 999) or 999)
    border_style = str(payload.get('border_style', previous.get('border_style', 'purple')))
    if border_style not in ('none','purple','red','green','orange','blue'): border_style = 'purple'
    case = {'id':case_id,'name':name.upper(),'emoji':str(payload.get('emoji') or previous.get('emoji') or '🎁'),
            'case_market_name':str(previous.get('case_market_name') or ''),
            'case_image_url':cover or previous.get('case_image_url',''),
            'price':price,'lo':min(x[2] for x in items),
            'hi':max(x[3] for x in items),'color':str(payload.get('color') or previous.get('color') or '#8065ff')[:16],
            'display_order':display_order, 'is_hit':bool(payload.get('is_hit', previous.get('is_hit', False))),
            'border_style':border_style,
            'items':items,'is_custom':case_id.startswith('custom_')}
    now=time.time()
    async with aiosqlite.connect(DB_PATH,timeout=30) as con:
        await con.execute('INSERT INTO custom_cases(id,payload,created_at,updated_at) VALUES(?,?,?,?) ON CONFLICT(id) DO UPDATE SET payload=excluded.payload,updated_at=excluded.updated_at',
                          (case_id,json.dumps(case,ensure_ascii=False),now,now))
        await con.commit()
    await load_custom_cases()
    return {'ok':True,'case':case}

@app.delete('/api/admin/case-builder/cases/{case_id}')
async def admin_case_builder_delete(case_id: str, user=Depends(authorized_user)):
    require_admin(user)
    if not case_id.startswith('custom_'): raise HTTPException(400,'Стандартные кейсы нельзя удалить')
    async with aiosqlite.connect(DB_PATH,timeout=30) as con:
        await con.execute('DELETE FROM custom_cases WHERE id=?',(case_id,))
        await con.commit()
    await load_custom_cases()
    return {'ok':True}

@app.post('/api/admin/case-builder/upload-cover')
async def admin_case_builder_upload_cover(payload: dict, user=Depends(authorized_user)):
    require_admin(user)
    data=str(payload.get('data') or '')
    if ',' in data: data=data.split(',',1)[1]
    try: raw=base64.b64decode(data,validate=True)
    except Exception: raise HTTPException(400,'Некорректное изображение')
    if len(raw)>5*1024*1024: raise HTTPException(413,'Максимальный размер обложки — 5 МБ')
    ext=str(payload.get('ext') or 'png').lower()
    if ext not in ('png','jpg','jpeg','webp'): raise HTTPException(400,'Формат: PNG, JPG или WEBP')
    folder=WEB_DIR/'assets'/'cases'/'custom'
    folder.mkdir(parents=True,exist_ok=True)
    filename='case-'+secrets.token_hex(8)+'.'+('jpg' if ext=='jpeg' else ext)
    (folder/filename).write_bytes(raw)
    return {'ok':True,'url':'/static/assets/cases/custom/'+filename}

@app.get('/api/admin/case-builder/image-check')
async def admin_case_builder_image_check(name: str, user=Depends(authorized_user)):
    require_admin(user)
    url=await get_catalog_image(name)
    return {'name':name,'image_url':url,'found':bool(url)}


@app.on_event('startup')
async def start_crash_background_worker():
    global _crash_worker_task
    if _crash_worker_task is None or _crash_worker_task.done():
        _crash_worker_task = asyncio.create_task(_crash_background_worker(), name='jakoni-crash-settlement')

@app.on_event('shutdown')
async def stop_crash_background_worker():
    global _crash_worker_task
    if _crash_worker_task is not None:
        _crash_worker_task.cancel()
        try:
            await _crash_worker_task
        except asyncio.CancelledError:
            pass
        _crash_worker_task = None


@app.get('/api/crash/state')
async def crash_state(user=Depends(authorized_user)):
    uid = int(user['id'])
    now = time.time()
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        await ensure_crash_schema(con)
        await con.commit()
        await con.execute('BEGIN IMMEDIATE')
        rd = await _crash_advance(con, now)
        cur = await con.execute(
            """SELECT stake_cents,status,remaining_stake_cents,partial_payout_cents,
               bet_kind,inventory_item_id,item_name,item_image,half_cashout_used,
               cashout_multiplier,payout_cents,payout_item_name,payout_item_image,
               payout_item_value_cents,auto_cashout_multiplier
               FROM crash_bets WHERE round_id=? AND user_id=?""",
            (rd['id'], uid)
        )
        bet = await cur.fetchone()
        cur = await con.execute(
            "SELECT COUNT(*),COALESCE(SUM(stake_cents),0) FROM crash_bets WHERE round_id=?",
            (rd['id'],)
        )
        count_row = await cur.fetchone()
        cur = await con.execute(
            "SELECT crash_at,crashed_at FROM crash_rounds WHERE status='crashed' ORDER BY id DESC LIMIT 10"
        )
        history = [{'multiplier':float(x[0] or 1)} for x in await cur.fetchall()]
        await con.commit()

    my_bet = None
    if bet:
        my_bet = {
            'stake_cents':int(bet[0] or 0), 'status':str(bet[1] or ''),
            'remaining_stake_cents':int(bet[2] or 0),
            'partial_payout_cents':int(bet[3] or 0),
            'bet_kind':str(bet[4] or 'balance'),
            'inventory_item_id':int(bet[5] or 0),
            'item_name':str(bet[6] or ''), 'item_image':str(bet[7] or ''),
            'half_cashout_used':bool(bet[8]),
            'cashout_multiplier':float(bet[9] or 0),
            'payout_cents':int(bet[10] or 0),
            'payout_item_name':str(bet[11] or ''),
            'payout_item_image':str(bet[12] or ''),
            'payout_item_value_cents':int(bet[13] or 0),
            'auto_cashout_multiplier':float(bet[14] or 0),
        }
    # Never disclose the committed crash point or its derived duration while
    # the round is live. Both values allow a client to predict the exact end.
    public_crash_at = rd['crash_at'] if rd['status'] == 'crashed' else None
    public_crash_duration = rd['duration'] if rd['status'] == 'crashed' else None
    return {
        'round': {
            'id':rd['id'], 'status':rd['status'], 'betting_until':rd['betting_until'],
            'started_at':rd['started_at'], 'crash_at':public_crash_at,
            'crash_duration':public_crash_duration, 'multiplier':rd['multiplier'],
            'server_time':rd['server_time'],
            'betting_seconds':max(0, round(rd['betting_until']-now, 1)) if rd['status']=='betting' else 0,
            'players':int(count_row[0] or 0), 'total_stake_cents':int(count_row[1] or 0),
            'seed_hash':rd['seed_hash'],
        },
        'my_bet':my_bet, 'history':history,
    }


@app.get('/api/crash/inventory')
async def crash_inventory(user=Depends(authorized_user)):
    uid = int(user['id'])
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        cur = await con.execute(
            """SELECT id,item_name,item_image,value_cents FROM user_inventory
               WHERE user_id=? AND status='available' AND value_cents>0
               ORDER BY created_at DESC,id DESC LIMIT 200""",
            (uid,)
        )
        rows = await cur.fetchall()
    return {'items':[
        {
            'id': int(r[0]),
            'name': str(r[1] or ''),
            # Telegram WebView may block old third-party CDN links. Resolve each
            # inventory image through our own proxy, which can use the catalogue,
            # refresh stale URLs and cache the image locally on Railway.
            'image': '/api/skin-image?name=' + quote(str(r[1] or ''), safe=''),
            'value_cents': int(r[3] or 0),
        }
        for r in rows
    ]}


@app.post('/api/crash/bet')
async def crash_bet(payload:dict, user=Depends(authorized_user)):
    uid = int(user['id'])
    try:
        stake = int(payload.get('stake_cents', 0) or 0)
        auto = float(payload.get('auto_cashout_multiplier', 0) or 0)
    except (TypeError, ValueError):
        raise HTTPException(400, 'Некорректная ставка')
    if stake < 100 or stake > 1_000_000:
        raise HTTPException(400, 'Ставка должна быть от 1 до 10000 🌑')
    if auto and (not 1.10 <= auto <= 100):
        raise HTTPException(400, 'Автовывод должен быть от 1.10x до 100x')
    now = time.time()
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        await ensure_crash_schema(con)
        await con.commit()
        await con.execute('BEGIN IMMEDIATE')
        rd = await _crash_advance(con, now)
        if rd['status'] != 'betting':
            await con.rollback()
            raise HTTPException(409, 'Приём ставок на этот раунд уже закрыт')
        cur = await con.execute('SELECT balance_cents,is_active FROM users WHERE user_id=?', (uid,))
        account = await cur.fetchone()
        if not account or not int(account[1] or 0):
            await con.rollback()
            raise HTTPException(403, 'Аккаунт не активен или не найден')
        if int(account[0] or 0) < stake:
            await con.rollback()
            raise HTTPException(400, 'Недостаточно JAKONI Moon для ставки')
        cur = await con.execute('SELECT 1 FROM crash_bets WHERE round_id=? AND user_id=?', (rd['id'],uid))
        if await cur.fetchone():
            await con.rollback()
            raise HTTPException(409, 'В этом раунде ставка уже сделана')
        await con.execute('UPDATE users SET balance_cents=balance_cents-? WHERE user_id=?', (stake,uid))
        await con.execute(
            """INSERT INTO crash_bets(round_id,user_id,stake_cents,status,created_at,
               remaining_stake_cents,bet_kind,auto_cashout_multiplier)
               VALUES(?,?,?,'active',?,?,'balance',?)""",
            (rd['id'],uid,stake,now,stake,auto)
        )
        await con.execute(
            "INSERT INTO ledger(user_id,amount_cents,reason) VALUES(?,?,?)",
            (uid,-stake,'Ставка Crash')
        )
        await con.execute(
            "INSERT INTO economy_events(user_id,event_type,amount_cents,details_json,created_at) VALUES(?,?,?,?,?)",
            (uid,'crash_bet',-stake,json.dumps({'round_id':rd['id'],'stake_cents':stake,'bet_kind':'balance'},ensure_ascii=False),now)
        )
        await con.commit()
    return {'ok':True,'round_id':rd['id'],'stake_cents':stake,'status':'active'}


@app.post('/api/crash/bet-item')
async def crash_bet_item(payload:dict, user=Depends(authorized_user)):
    uid = int(user['id'])
    try:
        item_id = int(payload.get('item_id', 0) or 0)
        auto = float(payload.get('auto_cashout_multiplier', 0) or 0)
    except (TypeError, ValueError):
        raise HTTPException(400, 'Некорректная ставка скином')
    if item_id <= 0:
        raise HTTPException(400, 'Выбери скин из инвентаря')
    if auto and (not 1.10 <= auto <= 100):
        raise HTTPException(400, 'Автовывод должен быть от 1.10x до 100x')
    now = time.time()
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        await ensure_crash_schema(con)
        await con.commit()
        await con.execute('BEGIN IMMEDIATE')
        rd = await _crash_advance(con, now)
        if rd['status'] != 'betting':
            await con.rollback()
            raise HTTPException(409, 'Приём ставок на этот раунд уже закрыт')
        cur = await con.execute(
            "SELECT item_name,item_image,value_cents FROM user_inventory WHERE id=? AND user_id=? AND status='available'",
            (item_id,uid)
        )
        item = await cur.fetchone()
        if not item:
            await con.rollback()
            raise HTTPException(404, 'Скин не найден или уже используется')
        stake = int(item[2] or 0)
        if stake < 100 or stake > 1_000_000:
            await con.rollback()
            raise HTTPException(400, 'Стоимость скина для ставки должна быть от 1 до 10000 🌑')
        cur = await con.execute('SELECT 1 FROM crash_bets WHERE round_id=? AND user_id=?', (rd['id'],uid))
        if await cur.fetchone():
            await con.rollback()
            raise HTTPException(409, 'В этом раунде ставка уже сделана')
        cur = await con.execute(
            "UPDATE user_inventory SET status='crash_bet' WHERE id=? AND user_id=? AND status='available'",
            (item_id,uid)
        )
        if cur.rowcount != 1:
            await con.rollback()
            raise HTTPException(409, 'Скин уже используется')
        await con.execute(
            """INSERT INTO crash_bets(round_id,user_id,stake_cents,status,created_at,
               remaining_stake_cents,bet_kind,inventory_item_id,item_name,item_image,auto_cashout_multiplier)
               VALUES(?,?,?,'active',?,?,'item',?,?,?,?)""",
            (rd['id'],uid,stake,now,stake,item_id,str(item[0] or ''),str(item[1] or ''),auto)
        )
        await con.execute(
            "INSERT INTO economy_events(user_id,event_type,amount_cents,details_json,created_at) VALUES(?,?,?,?,?)",
            (uid,'crash_bet_item',-stake,json.dumps({'round_id':rd['id'],'stake_cents':stake,'item_id':item_id,'item_name':str(item[0] or '')},ensure_ascii=False),now)
        )
        await con.commit()
    return {'ok':True,'round_id':rd['id'],'stake_cents':stake,'item_name':str(item[0] or ''),'status':'active'}


def _crash_point_from_seed(seed):
    digest = hashlib.sha256(seed.encode('utf-8')).digest()
    value = int.from_bytes(digest[:8], 'big') / float(2**64)
    return max(1.00, min(100.00, round(0.99 / max(0.0001, 1.0-value), 2)))



async def _crash_settle_payout(con, uid, payout_cents, bet_kind, round_id, multiplier, now):
    payout_cents=max(0,int(payout_cents or 0))
    if payout_cents<=0:
        return {'balance_cents':0,'item_name':'','item_image':'','item_value_cents':0}
    if bet_kind!='item':
        await con.execute('UPDATE users SET balance_cents=balance_cents+?,total_earned_cents=total_earned_cents+? WHERE user_id=?',(payout_cents,payout_cents,uid))
        return {'balance_cents':payout_cents,'item_name':'','item_image':'','item_value_cents':0}
    # Skin stake cashouts are paid primarily as a skin at the cashout value.
    # If there is no exact catalog value, accept only a skin 1-25% below payout;
    # the price difference is credited to the user's Moon balance.
    min_skin_value=max(2500, int(payout_cents * 0.75 + 0.9999))
    cur=await con.execute('''SELECT market_hash_name,display_name,image_url,price_cents FROM upgrade_catalog
        WHERE price_cents BETWEEN ? AND ? ORDER BY price_cents DESC LIMIT 1''',(min_skin_value,payout_cents))
    item=await cur.fetchone()
    if not item:
        # No eligible skin within the allowed 1-25% band: pay the exact value in balance.
        await con.execute('UPDATE users SET balance_cents=balance_cents+?,total_earned_cents=total_earned_cents+? WHERE user_id=?',(payout_cents,payout_cents,uid))
        return {'balance_cents':payout_cents,'item_name':'','item_image':'','item_value_cents':0,'fallback':'balance_no_skin_in_25_percent_band'}
    value=int(item[3] or 0); name=str(item[1] or item[0]); image=str(item[2] or ('/api/skin-image?name='+quote(str(item[0]))))
    await con.execute("INSERT INTO user_inventory(user_id,item_name,item_image,value_cents,status,source) VALUES(?,?,?,?,?,?)",(uid,str(item[0]),image,value,'available',f'crash_win:{round_id}'))
    remainder=max(0,payout_cents-value)
    if remainder:
        await con.execute('UPDATE users SET balance_cents=balance_cents+?,total_earned_cents=total_earned_cents+? WHERE user_id=?',(remainder,remainder,uid))
    await con.execute('UPDATE crash_bets SET payout_item_name=?,payout_item_image=?,payout_item_value_cents=? WHERE round_id=? AND user_id=?',(name,image,value,round_id,uid))
    return {'balance_cents':remainder,'item_name':name,'item_image':image,'item_value_cents':value}

@app.post('/api/crash/cashout')
async def crash_cashout(payload:dict,user=Depends(authorized_user)):
    uid=int(user['id']); now=time.time()
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        await ensure_crash_schema(con); await con.commit(); await con.execute('BEGIN IMMEDIATE')
        rd=await _crash_advance(con,now)
        cur=await con.execute('SELECT stake_cents,status,remaining_stake_cents,partial_payout_cents,bet_kind,inventory_item_id,half_cashout_used FROM crash_bets WHERE round_id=? AND user_id=?',(rd['id'],uid)); bet=await cur.fetchone()
        if not bet or bet[1]!='active' or rd['status']!='running':
            await con.rollback(); raise HTTPException(409,'Вывод уже недоступен или ставка не найдена')
        elapsed=max(0,now-rd['started_at']); multiplier=round(_crash_live_multiplier(rd['crash_at'], elapsed),2)
        if now>=rd['started_at']+rd['duration'] or multiplier>=rd['crash_at']:
            if str(bet[4] or 'balance')=='item' and int(bet[5] or 0):
                await con.execute("UPDATE user_inventory SET status='consumed' WHERE id=? AND user_id=? AND status='crash_bet'",(int(bet[5]),uid))
            # Loss means no refund, no replacement skin and no balance credit.
            await con.execute("UPDATE crash_bets SET status='lost',remaining_stake_cents=0 WHERE round_id=? AND user_id=? AND status='active'",(rd['id'],uid)); await con.commit()
            raise HTTPException(409,'Раунд уже завершился')
        half=bool(payload.get('half',False))
        if half and int(bet[6] or 0):
            await con.rollback(); raise HTTPException(409,'Забрать половину можно только один раз за раунд')
        remaining=int(bet[2] or 0)
        payout=int(remaining*multiplier/2) if half else int(remaining*multiplier)
        new_remaining=remaining//2 if half else 0
        new_status='active' if half and new_remaining>0 else 'cashed'
        cur=await con.execute("UPDATE crash_bets SET status=?,cashout_multiplier=?,payout_cents=payout_cents+?,partial_payout_cents=partial_payout_cents+?,remaining_stake_cents=?,cashed_at=?,half_cashout_used=CASE WHEN ? THEN 1 ELSE half_cashout_used END WHERE round_id=? AND user_id=? AND status='active'",(new_status,multiplier,payout,payout,new_remaining,now,1 if half else 0,rd['id'],uid))
        if cur.rowcount!=1: await con.rollback(); raise HTTPException(409,'Ставка уже рассчитана')
        reward=await _crash_settle_payout(con,uid,payout,str(bet[4] or 'balance'),rd['id'],multiplier,now)
        if str(bet[4] or 'balance')=='item' and int(bet[5] or 0):
            await con.execute("UPDATE user_inventory SET status='consumed' WHERE id=? AND user_id=? AND status='crash_bet'",(int(bet[5]),uid))
        await con.execute("INSERT INTO economy_events(user_id,event_type,amount_cents,details_json,created_at) VALUES(?,?,?,?,?)",(uid,'crash_half_cashout' if half else 'crash_cashout',payout,json.dumps({'round_id':rd['id'],'multiplier':multiplier,'stake_cents':int(bet[0]),'remaining_stake_cents':new_remaining,'reward':reward},ensure_ascii=False),now))
        await con.commit()
    return {'ok':True,'multiplier':multiplier,'payout_cents':payout,'remaining_stake_cents':new_remaining,'half':half,'reward':reward}


# =========================================================
# JAKONI UP GIVEAWAYS — ticketed draws
# =========================================================
async def ensure_giveaway_schema(con):
    await con.execute("""CREATE TABLE IF NOT EXISTS giveaways (
        id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT NOT NULL, description TEXT NOT NULL DEFAULT '',
        prize_type TEXT NOT NULL DEFAULT 'catalog', prize_name TEXT NOT NULL, prize_image_url TEXT NOT NULL DEFAULT '',
        prize_value_cents INTEGER NOT NULL DEFAULT 0, prize_catalog_name TEXT NOT NULL DEFAULT '',
        entry_type TEXT NOT NULL DEFAULT 'free', ticket_price_cents INTEGER NOT NULL DEFAULT 0,
        starts_at REAL NOT NULL DEFAULT 0, ends_at REAL NOT NULL, winner_count INTEGER NOT NULL DEFAULT 1,
        max_tickets_per_user INTEGER NOT NULL DEFAULT 0, max_participants INTEGER NOT NULL DEFAULT 0,
        status TEXT NOT NULL DEFAULT 'active', created_at REAL NOT NULL, finished_at REAL NOT NULL DEFAULT 0,
        result_json TEXT NOT NULL DEFAULT '{}'
    )""")
    await con.execute("""CREATE TABLE IF NOT EXISTS giveaway_entries (
        id INTEGER PRIMARY KEY AUTOINCREMENT, giveaway_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
        ticket_count INTEGER NOT NULL DEFAULT 0, paid_cents INTEGER NOT NULL DEFAULT 0,
        created_at REAL NOT NULL, updated_at REAL NOT NULL, UNIQUE(giveaway_id,user_id)
    )""")
    await con.execute("""CREATE TABLE IF NOT EXISTS giveaway_winners (
        id INTEGER PRIMARY KEY AUTOINCREMENT, giveaway_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
        ticket_number INTEGER NOT NULL DEFAULT 0, display_name TEXT NOT NULL DEFAULT '',
        prize_name TEXT NOT NULL, prize_type TEXT NOT NULL, awarded_at REAL NOT NULL,
        UNIQUE(giveaway_id,user_id)
    )""")
    cur = await con.execute('PRAGMA table_info(giveaways)')
    giveaway_columns = {row[1] for row in await cur.fetchall()}
    if 'conditions_json' not in giveaway_columns:
        await con.execute("ALTER TABLE giveaways ADD COLUMN conditions_json TEXT NOT NULL DEFAULT '{}'")
    # Normalize legacy free entries created before the one-ticket rule was enforced.
    await con.execute("UPDATE giveaway_entries SET ticket_count=1,paid_cents=0 WHERE ticket_count>1 AND giveaway_id IN (SELECT id FROM giveaways WHERE entry_type='free')")
    await con.execute('CREATE INDEX IF NOT EXISTS idx_giveaways_status_end ON giveaways(status,ends_at)')
    await con.execute('CREATE INDEX IF NOT EXISTS idx_giveaway_entries_giveaway ON giveaway_entries(giveaway_id)')
    # Schema setup above may execute UPDATE/ALTER statements. Commit them here so
    # callers can safely start their own BEGIN IMMEDIATE transaction afterwards.
    await con.commit()


async def giveaway_public_rows(con, uid=0, completed=False, limit=30):
    status = 'completed' if completed else 'active'
    cur = await con.execute("""SELECT g.id,g.title,g.description,g.prize_type,g.prize_name,g.prize_image_url,
        g.prize_value_cents,g.entry_type,g.ticket_price_cents,g.ends_at,g.winner_count,g.max_tickets_per_user,
        g.max_participants,g.status,
        (SELECT COUNT(*) FROM giveaway_entries e WHERE e.giveaway_id=g.id),
        (SELECT COALESCE(SUM(ticket_count),0) FROM giveaway_entries e WHERE e.giveaway_id=g.id),
        COALESCE((SELECT ticket_count FROM giveaway_entries e WHERE e.giveaway_id=g.id AND e.user_id=?),0),
        COALESCE(g.conditions_json,'{}'),COALESCE(g.prize_catalog_name,'')
        FROM giveaways g WHERE g.status=? ORDER BY g.ends_at ASC LIMIT ?""", (uid,status,limit))
    rows=await cur.fetchall(); out=[]
    for r in rows:
        cur=await con.execute("SELECT user_id,display_name FROM giveaway_winners WHERE giveaway_id=? ORDER BY id",(r[0],))
        winners=[{'user_id':int(w[0]),'display_name':w[1]} for w in await cur.fetchall()]
        out.append({'id':int(r[0]),'title':r[1],'description':r[2],'prize_type':r[3],'prize_name':r[4],
            'prize_image_url':r[5],'prize_value_cents':int(r[6] or 0),'entry_type':r[7],
            'ticket_price_cents':int(r[8] or 0),'ends_at':float(r[9]),'winner_count':int(r[10]),
            'max_tickets_per_user':int(r[11]),'max_participants':int(r[12]),'status':r[13],
            'participants':int(r[14] or 0),'total_tickets':int(r[15] or 0),'my_tickets':int(r[16] or 0),
            'conditions':(json.loads(r[17] or '{}') if r[17] else {}),'prize_catalog_name':r[18] or '', 'winners':winners})
    return out


async def finalize_giveaway(con, giveaway_id):
    cur=await con.execute('SELECT id,title,prize_type,prize_name,prize_image_url,prize_value_cents,winner_count,status FROM giveaways WHERE id=?',(giveaway_id,))
    g=await cur.fetchone()
    if not g or g[7] != 'active':
        return None
    cur=await con.execute('SELECT user_id,ticket_count FROM giveaway_entries WHERE giveaway_id=? AND ticket_count>0',(giveaway_id,))
    entries=[(int(r[0]),int(r[1])) for r in await cur.fetchall()]
    total=sum(n for _,n in entries)
    selected=[]
    pool=entries[:]
    rng=secrets.SystemRandom()
    for draw_index in range(min(int(g[6] or 1),len(pool))):
        pool_total=sum(n for _,n in pool)
        if pool_total<=0: break
        pick=rng.randrange(pool_total)
        chosen=None
        for user_id,count in pool:
            if pick<count:
                chosen=user_id;break
            pick-=count
        if chosen is None: break
        selected.append(chosen)
        pool=[x for x in pool if x[0]!=chosen]
    winners=[]
    for idx,uid in enumerate(selected,1):
        cur=await con.execute('SELECT display_name FROM app_user_profiles WHERE user_id=?',(uid,)); profile_row=await cur.fetchone()
        display=(profile_row[0] if profile_row and profile_row[0] else f'Игрок {str(uid)[-4:]}')
        await con.execute('INSERT OR IGNORE INTO giveaway_winners(giveaway_id,user_id,ticket_number,display_name,prize_name,prize_type,awarded_at) VALUES(?,?,?,?,?,?,?)',
            (giveaway_id,uid,idx,display,g[3],g[2],time.time()))
        if g[2]=='catalog':
            await con.execute("INSERT INTO user_inventory(user_id,item_name,item_image,value_cents,status,source) VALUES(?,?,?,?, 'available',?)",
                (uid,g[3],g[4],int(g[5] or 0),f'giveaway:{giveaway_id}'))
        winners.append({'user_id':uid,'display_name':display,'place':idx})
    result={'participants':len(entries),'total_tickets':total,'winners':winners,'prize_name':g[3],'prize_type':g[2]}
    await con.execute("UPDATE giveaways SET status='completed',finished_at=?,result_json=? WHERE id=? AND status='active'",
        (time.time(),json.dumps(result,ensure_ascii=False),giveaway_id))
    return result


@app.get('/api/giveaways')
async def list_giveaways(user=Depends(authorized_user)):
    uid=int(user['id'])
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        await ensure_giveaway_schema(con)
        active=await giveaway_public_rows(con,uid,False,50)
        completed=await giveaway_public_rows(con,uid,True,12)
        for item in active+completed:
            if item.get('prize_type')=='catalog' and (not str(item.get('prize_image_url') or '').strip() or not str(item.get('prize_image_url') or '').startswith('/static/')):
                resolved=await get_catalog_image(item.get('prize_catalog_name') or item.get('prize_name'))
                if resolved:
                    item['prize_image_url']=resolved
                    await con.execute('UPDATE giveaways SET prize_image_url=? WHERE id=? AND (prize_image_url IS NULL OR prize_image_url=\'\')',(resolved,int(item['id'])))
        await con.commit()
    return {'active':active,'completed':completed}


@app.post('/api/giveaways/{giveaway_id}/join')
async def join_giveaway(giveaway_id:int,payload:dict,user=Depends(authorized_user)):
    uid=int(user['id']); raw_tickets=int(payload.get('tickets',1) or 1); now=time.time()
    if raw_tickets < 1 or raw_tickets > 1000:
        raise HTTPException(400,'Количество билетов должно быть от 1 до 1000')
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        await ensure_giveaway_schema(con)
        # Schema preparation is complete before this endpoint later starts BEGIN IMMEDIATE.
        await con.commit()
        cur=await con.execute("SELECT title,entry_type,ticket_price_cents,ends_at,max_tickets_per_user,max_participants,status,conditions_json FROM giveaways WHERE id=?",(giveaway_id,))
        g=await cur.fetchone()
        if not g or g[6]!='active' or now>=float(g[3]):
            raise HTTPException(410,'Этот розыгрыш уже завершён')
        conditions={}
        try: conditions=json.loads(g[7] or '{}')
        except Exception: conditions={}
        channel=str(conditions.get('telegram_channel') or '').strip()
        if channel:
            if not await verify_task_subscription((None,None,None,None,None,channel), uid):
                raise HTTPException(403,'Для участия подпишись на указанный Telegram-канал, затем нажми «Принять участие» ещё раз.')
        min_deposit=int(conditions.get('min_lifetime_deposit_cents') or 0)
        deposit_period=max(0,int(conditions.get('min_deposit_period_seconds') or 0))
        if min_deposit>0:
            # Ensure the payment ledger exists even on older SQLite databases,
            # then add the base-credit columns before checking lifetime deposits.
            await con.execute('''CREATE TABLE IF NOT EXISTS star_payments (
                id INTEGER PRIMARY KEY AUTOINCREMENT, payload TEXT NOT NULL UNIQUE,
                user_id INTEGER NOT NULL, stars INTEGER NOT NULL DEFAULT 0,
                credit_cents INTEGER NOT NULL DEFAULT 0, status TEXT NOT NULL DEFAULT 'pending',
                telegram_charge_id TEXT NOT NULL DEFAULT '', provider_charge_id TEXT NOT NULL DEFAULT '',
                created_at REAL NOT NULL DEFAULT 0, paid_at REAL NOT NULL DEFAULT 0,
                refunded_at REAL NOT NULL DEFAULT 0
            )''')
            await ensure_profile_progress_schema(con)
            # End any schema-migration transaction before acquiring the write lock.
            await con.commit()
            if deposit_period>0:
                period_start=now-deposit_period
                cur=await con.execute("SELECT COALESCE(SUM(CASE WHEN base_credit_cents>0 THEN base_credit_cents ELSE credit_cents END),0) FROM star_payments WHERE user_id=? AND status='paid' AND CASE WHEN paid_at>0 THEN paid_at ELSE created_at END>=?",(uid,period_start))
            else:
                cur=await con.execute("SELECT COALESCE(SUM(CASE WHEN base_credit_cents>0 THEN base_credit_cents ELSE credit_cents END),0) FROM star_payments WHERE user_id=? AND status='paid'",(uid,))
            deposited=int((await cur.fetchone())[0] or 0)
            if deposited < min_deposit:
                period_label={86400:'за последние сутки',172800:'за последние 2 дня',259200:'за последние 3 дня',604800:'за последние 7 дней',1209600:'за последние 14 дней',2592000:'за последние 30 дней'}.get(deposit_period,'за всё время' if deposit_period==0 else 'за выбранный период')
                raise HTTPException(403,f'Для участия нужен депозит не менее {min_deposit/100:.2f} 🌑 {period_label}. Сейчас учтено {deposited/100:.2f} 🌑.')
        is_free=(g[1]=='free')
        tickets=1 if is_free else raw_tickets
        if is_free and raw_tickets!=1:
            raise HTTPException(400,'В бесплатном розыгрыше доступен только один билет на пользователя.')
        await con.execute('BEGIN IMMEDIATE')
        cur=await con.execute("SELECT entry_type,ticket_price_cents,ends_at,max_tickets_per_user,max_participants,status FROM giveaways WHERE id=?",(giveaway_id,))
        g=await cur.fetchone()
        if not g or g[5]!='active' or now>=float(g[2]):
            await con.rollback();raise HTTPException(410,'Этот розыгрыш уже завершён')
        cur=await con.execute('SELECT ticket_count FROM giveaway_entries WHERE giveaway_id=? AND user_id=?',(giveaway_id,uid)); old=await cur.fetchone(); old_count=int(old[0]) if old else 0
        if g[0]=='free' and old_count>0:
            await con.rollback();raise HTTPException(409,'В бесплатном розыгрыше можно получить только один билет. Ты уже участвуешь.')
        if g[0]=='free': tickets=1
        if int(g[3])>0 and old_count+tickets>int(g[3]):
            await con.rollback();raise HTTPException(400,f'Можно купить не более {g[3]} билетов на одного игрока')
        if not old and int(g[4])>0:
            cur=await con.execute('SELECT COUNT(*) FROM giveaway_entries WHERE giveaway_id=?',(giveaway_id,)); count=int((await cur.fetchone())[0] or 0)
            if count>=int(g[4]): await con.rollback();raise HTTPException(400,'Лимит участников уже достигнут')
        price=int(g[1] or 0) if g[0]=='paid' else 0; total=price*tickets
        if total:
            cur=await con.execute('SELECT balance_cents FROM users WHERE user_id=? AND is_active=1',(uid,)); bal=await cur.fetchone()
            if not bal or int(bal[0])<total: await con.rollback();raise HTTPException(400,'Недостаточно кристаллов для покупки билетов')
            await con.execute('UPDATE users SET balance_cents=balance_cents-? WHERE user_id=?',(total,uid))
            await con.execute('INSERT INTO ledger(user_id,amount_cents,reason) VALUES(?,?,?)',(uid,-total,f'Билеты розыгрыша #{giveaway_id} · {tickets} шт.'))
            balance=int(bal[0])-total
        else:
            cur=await con.execute('SELECT balance_cents FROM users WHERE user_id=?',(uid,)); bal=await cur.fetchone();balance=int(bal[0]) if bal else 0
        await con.execute("""INSERT INTO giveaway_entries(giveaway_id,user_id,ticket_count,paid_cents,created_at,updated_at)
            VALUES(?,?,?,?,?,?) ON CONFLICT(giveaway_id,user_id) DO UPDATE SET
            ticket_count=ticket_count+excluded.ticket_count,paid_cents=paid_cents+excluded.paid_cents,updated_at=excluded.updated_at""",
            (giveaway_id,uid,tickets,total,now,now))
        await con.commit()
    return {'ok':True,'my_tickets':old_count+tickets,'balance_cents':balance,'charged_cents':total}


@app.get('/api/admin/giveaways/catalog')
async def admin_giveaway_catalog(q:str='',user=Depends(authorized_user)):
    require_admin(user);term=f"%{str(q).strip()[:80]}%"
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        cur=await con.execute("SELECT market_hash_name,display_name,image_url,price_cents FROM upgrade_catalog WHERE market_hash_name NOT LIKE 'DOTA2::%' AND (market_hash_name LIKE ? OR display_name LIKE ?) ORDER BY display_name COLLATE NOCASE LIMIT 30",(term,term));rows=await cur.fetchall()
    items=[]
    for r in rows:
        image=str(r[2] or '').strip()
        if not image or not image.startswith('/static/'):
            image=await get_catalog_image(r[0]) or image
        items.append({'name':r[0],'display_name':r[1],'image':image,'price_cents':int(r[3] or 0)})
    return {'items':items}


@app.get('/api/admin/giveaways')
async def admin_list_giveaways(user=Depends(authorized_user)):
    require_admin(user)
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        await ensure_giveaway_schema(con)
        cur=await con.execute("""SELECT g.id,g.title,g.prize_name,g.status,g.ends_at,
            (SELECT COUNT(*) FROM giveaway_entries e WHERE e.giveaway_id=g.id),
            (SELECT COALESCE(SUM(ticket_count),0) FROM giveaway_entries e WHERE e.giveaway_id=g.id)
            FROM giveaways g ORDER BY g.id DESC LIMIT 100""")
        rows=await cur.fetchall()
        giveaways=[]
        for r in rows:
            wc=await con.execute('SELECT display_name,user_id FROM giveaway_winners WHERE giveaway_id=? ORDER BY id',(r[0],))
            winners=[{'display_name':w[0],'user_id':int(w[1])} for w in await wc.fetchall()]
            giveaways.append({'id':int(r[0]),'title':r[1],'prize_name':r[2],'status':r[3],'ends_at':float(r[4]),'participants':int(r[5] or 0),'total_tickets':int(r[6] or 0),'winners':winners})
    return {'giveaways':giveaways}


@app.post('/api/admin/giveaways')
async def admin_create_giveaway(payload:dict,user=Depends(authorized_user)):
    require_admin(user)
    title=str(payload.get('title','')).strip()[:120];desc=str(payload.get('description','')).strip()[:500]
    ptype=str(payload.get('prize_type','catalog'));entry=str(payload.get('entry_type','free'))
    try:
        ends=float(payload.get('ends_at') or 0)
        ticket_price=max(0,int(payload.get('ticket_price_cents') or 0))
        winners=max(1,min(20,int(payload.get('winner_count') or 1)))
        max_tickets=max(0,min(100000,int(payload.get('max_tickets_per_user') or 0)))
        max_participants=max(0,min(1000000,int(payload.get('max_participants') or 0)))
    except (TypeError,ValueError,OverflowError):
        raise HTTPException(400,'Проверь дату завершения, цену билета и лимиты розыгрыша')
    raw_conditions=payload.get('conditions') or {}
    if not isinstance(raw_conditions,dict):
        raise HTTPException(400,'Некорректные условия участия')
    channel=str(raw_conditions.get('telegram_channel') or '').strip()
    if channel:
        channel=channel.replace('https://t.me/','').replace('http://t.me/','').replace('t.me/','').strip().strip('/').split('?',1)[0].lstrip('@')
        if not (re.fullmatch(r'[A-Za-z0-9_]{5,32}',channel) or re.fullmatch(r'-100\d{5,20}',channel)):
            raise HTTPException(400,'Укажи корректный @username канала или числовой ID канала')
    try:
        min_deposit=max(0,min(100000000,int(raw_conditions.get('min_lifetime_deposit_cents') or 0)))
        deposit_period=max(0,int(raw_conditions.get('min_deposit_period_seconds') or 0))
    except (TypeError,ValueError,OverflowError):
        raise HTTPException(400,'Некорректный минимальный депозит или период')
    allowed_deposit_periods={0,86400,172800,259200,604800,1209600,2592000}
    if deposit_period not in allowed_deposit_periods:
        raise HTTPException(400,'Выбери допустимый период проверки депозита')
    sponsor_url=str(raw_conditions.get('telegram_join_url') or '').strip()[:500]
    if sponsor_url and not re.fullmatch(r'https://t\.me/(?:\+[A-Za-z0-9_-]+|[A-Za-z0-9_]{5,32}(?:\?[^\s]*)?)',sponsor_url):
        raise HTTPException(400,'Ссылка спонсора должна быть вида https://t.me/...')
    conditions={'telegram_channel':channel,'telegram_join_url':sponsor_url,'min_lifetime_deposit_cents':min_deposit,'min_deposit_period_seconds':deposit_period}
    if entry=='free': max_tickets=1
    if not title or ends<=time.time():raise HTTPException(400,'Укажи название и будущую дату завершения')
    if entry not in ('free','paid') or (entry=='paid' and ticket_price<1):raise HTTPException(400,'Укажи корректный тип входа и цену билета')
    if ptype=='catalog':
        catalog_name=str(payload.get('prize_catalog_name','')).strip()
        async with aiosqlite.connect(DB_PATH, timeout=30) as con:
            cur=await con.execute('SELECT display_name,image_url,price_cents FROM upgrade_catalog WHERE market_hash_name=?',(catalog_name,));pr=await cur.fetchone()
        if not pr:raise HTTPException(400,'Скин не найден в каталоге')
        prize_name,prize_image,prize_value=pr[0],str(pr[1] or '').strip(),int(pr[2] or 0)
        # Prefer the same locally cached artwork used by inventory cards; remote/missing
        # catalogue URLs are a common cause of blank prize art inside Telegram WebView.
        if not prize_image or not prize_image.startswith('/static/'):
            resolved_image=await get_catalog_image(catalog_name)
            if resolved_image:
                prize_image=resolved_image
        if prize_image and not prize_image.startswith('/static/'):
            try:
                local_image=await cache_skin_image(prize_image,prize_name)
                if local_image: prize_image=local_image
            except Exception:
                pass
    elif ptype=='manual':
        prize_name=str(payload.get('prize_name','')).strip()[:120]
        try:
            prize_value=max(0,min(100000000,int(payload.get('prize_value_cents') or 0)))
        except (TypeError,ValueError,OverflowError):
            raise HTTPException(400,'Некорректная стоимость приза')
        prize_image=''
        if not prize_name:raise HTTPException(400,'Укажи название приза')
        image_data=str(payload.get('prize_image_base64') or '').strip()
        if image_data:
            try:
                header,encoded=image_data.split(',',1);raw=base64.b64decode(encoded,validate=True)
            except Exception:raise HTTPException(400,'Некорректное изображение приза')
            if len(raw)>3*1024*1024:raise HTTPException(400,'Изображение должно быть до 3 МБ')
            if raw.startswith(b'\x89PNG\r\n\x1a\n'):ext='png'
            elif raw.startswith(b'\xff\xd8\xff'):ext='jpg'
            elif raw.startswith(b'RIFF') and raw[8:12]==b'WEBP':ext='webp'
            else:raise HTTPException(400,'Поддерживаются PNG, JPG и WEBP')
            import uuid
            folder=WEB_DIR/'giveaway-prizes';folder.mkdir(parents=True,exist_ok=True)
            filename=f'prize_{uuid.uuid4().hex[:14]}.{ext}';(folder/filename).write_bytes(raw);prize_image='/static/giveaway-prizes/'+filename
    else:raise HTTPException(400,'Неизвестный тип приза')
    now=time.time()
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        await ensure_giveaway_schema(con)
        cur=await con.execute("""INSERT INTO giveaways(title,description,prize_type,prize_name,prize_image_url,prize_value_cents,prize_catalog_name,entry_type,ticket_price_cents,ends_at,winner_count,max_tickets_per_user,max_participants,conditions_json,status,created_at)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,'active',?)""",(title,desc,ptype,prize_name,prize_image,prize_value,catalog_name if ptype=='catalog' else '',entry,ticket_price,ends,winners,max_tickets,max_participants,json.dumps(conditions,ensure_ascii=False),now))
        gid=cur.lastrowid;await con.commit()
    return {'ok':True,'id':gid}



@app.get('/api/admin/race/completions')
async def admin_race_completions(user=Depends(authorized_user)):
    require_admin(user)
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        await ensure_race_completion_schema(con)
        cur=await con.execute("SELECT id,started_at,ended_at,winners_json,status,created_at FROM race_completions ORDER BY id DESC LIMIT 10")
        rows=await cur.fetchall()
        output=[]
        for row in rows:
            try: winners=json.loads(row[3] or '[]')
            except Exception: winners=[]
            cur2=await con.execute("SELECT place,user_id,action,reason,decided_at,telegram_sent FROM race_completion_decisions WHERE completion_id=? ORDER BY place",(int(row[0]),))
            decisions=[{'place':int(x[0]),'user_id':int(x[1]),'action':x[2],'reason':x[3],'decided_at':float(x[4]),'telegram_sent':bool(x[5])} for x in await cur2.fetchall()]
            decided={x['place']:x for x in decisions}
            for w in winners: w['decision']=decided.get(int(w.get('place',0)))
            output.append({'id':int(row[0]),'started_at':float(row[1]),'ended_at':float(row[2]),'status':row[4],'winners':winners})
    return {'completions':output}


@app.post('/api/admin/race/completions/{completion_id}/decision')
async def admin_race_completion_decision(completion_id:int,payload:dict,user=Depends(authorized_user)):
    require_admin(user)
    place=int(payload.get('place',0) or 0)
    action=str(payload.get('action','')).lower().strip()
    reason=str(payload.get('reason','')).strip()[:500]
    if not 1<=place<=10 or action not in ('award','cancel'):
        raise HTTPException(400,'Некорректное решение по призу')
    if not reason:
        raise HTTPException(400,'Укажи причину решения — она будет отправлена пользователю')
    now=time.time(); uid=0; winner=None; message=''
    async with aiosqlite.connect(DB_PATH,timeout=30) as con:
        await ensure_race_completion_schema(con)
        await con.execute('BEGIN IMMEDIATE')
        cur=await con.execute('SELECT winners_json,status FROM race_completions WHERE id=?',(completion_id,))
        comp=await cur.fetchone()
        if not comp:
            await con.rollback(); raise HTTPException(404,'Завершённая гонка не найдена')
        try: winners=json.loads(comp[0] or '[]')
        except Exception: winners=[]
        winner=next((w for w in winners if int(w.get('place',0))==place),None)
        if not winner:
            await con.rollback(); raise HTTPException(404,'Победитель этого места не найден')
        uid=int(winner['user_id'])
        cur=await con.execute('SELECT 1 FROM race_completion_decisions WHERE completion_id=? AND place=?',(completion_id,place))
        if await cur.fetchone():
            await con.rollback(); raise HTTPException(409,'Решение по этому призу уже принято')
        if action=='award':
            if winner.get('prize_type')=='skin' and winner.get('skin_name'):
                cur=await con.execute('SELECT image_url,price_cents FROM upgrade_catalog WHERE market_hash_name=? OR display_name=? LIMIT 1',(winner['skin_name'],winner['skin_name']))
                item=await cur.fetchone()
                image=str((item[0] if item else '') or winner.get('skin_image_url') or '')
                value=int((item[1] if item else 0) or winner.get('reward_cents') or 0)
                await con.execute("INSERT INTO user_inventory(user_id,item_name,item_image,value_cents,status,source) VALUES(?,?,?,?, 'available',?)",(uid,winner['skin_name'],image,value,f'referral_race:{completion_id}:{place}'))
                prize_text='скин «'+str(winner['skin_name'])+'»'
            else:
                amount=int(winner.get('reward_cents') or 0)
                if amount>0:
                    cur=await con.execute('UPDATE users SET balance_cents=balance_cents+?,total_earned_cents=total_earned_cents+? WHERE user_id=?',(amount,amount,uid))
                    if cur.rowcount!=1:
                        await con.rollback(); raise HTTPException(404,'Пользователь не найден')
                    await con.execute('INSERT INTO ledger(user_id,amount_cents,reason) VALUES(?,?,?)',(uid,amount,f'Приз реферальной гонки #{completion_id}, место {place}'))
                prize_text=f'{amount/100:.2f} 🌑'
            message=f'🏁 Реферальная гонка завершена!\n\nТы занял(а) {place} место. Администратор подтвердил выдачу твоего приза: {prize_text}.\n\nКомментарий: {reason}'
        else:
            message=f'🏁 Реферальная гонка завершена.\n\nТы занял(а) {place} место, но выдача приза отменена администратором.\n\nПричина: {reason}'
        await con.execute('INSERT INTO race_completion_decisions(completion_id,place,user_id,action,reason,decided_at,telegram_sent) VALUES(?,?,?,?,?,?,0)',(completion_id,place,uid,action,reason,now))
        cur=await con.execute('SELECT COUNT(*) FROM race_completion_decisions WHERE completion_id=?',(completion_id,)); decided=int((await cur.fetchone())[0])
        if decided>=len(winners): await con.execute("UPDATE race_completions SET status='processed' WHERE id=?",(completion_id,))
        await con.commit()
    try:
        await telegram_bot_api('sendMessage',{'chat_id':uid,'text':message})
        async with aiosqlite.connect(DB_PATH,timeout=30) as con:
            await con.execute('UPDATE race_completion_decisions SET telegram_sent=1 WHERE completion_id=? AND place=?',(completion_id,place)); await con.commit()
    except Exception as exc:
        print(f'[JAKONI_RACE_DM_FAILED] user={uid} completion={completion_id} place={place} error={type(exc).__name__}')
    return {'ok':True,'user_id':uid,'action':action}


@app.post('/api/admin/race/completions/{completion_id}/retry-notification')
async def admin_retry_race_notification(completion_id:int,payload:dict,user=Depends(authorized_user)):
    require_admin(user)
    place=int(payload.get('place',0) or 0)
    async with aiosqlite.connect(DB_PATH,timeout=30) as con:
        await ensure_race_completion_schema(con)
        cur=await con.execute("""SELECT w.winners_json,d.user_id,d.action,d.reason,d.telegram_sent
            FROM race_completions w JOIN race_completion_decisions d ON d.completion_id=w.id
            WHERE w.id=? AND d.place=?""",(completion_id,place))
        row=await cur.fetchone()
        if not row:
            raise HTTPException(404,'Решение по этому месту не найдено')
        try: winners=json.loads(row[0] or '[]')
        except Exception: winners=[]
        winner=next((x for x in winners if int(x.get('place',0))==place),None)
        if not winner: raise HTTPException(404,'Победитель не найден')
        uid=int(row[1]); action=str(row[2]); reason=str(row[3] or '')
        if bool(row[4]): return {'ok':True,'already_sent':True}
    if action=='award':
        prize_text=('скин «'+str(winner.get('skin_name') or 'предмет')+'»'
                    if winner.get('prize_type')=='skin' and winner.get('skin_name')
                    else f"{int(winner.get('reward_cents') or 0)/100:.2f} 🌑")
        message=f'🏁 Реферальная гонка завершена!\n\nТы занял(а) {place} место. Администратор подтвердил выдачу твоего приза: {prize_text}.\n\nКомментарий: {reason}'
    else:
        message=f'🏁 Реферальная гонка завершена.\n\nТы занял(а) {place} место, но выдача приза отменена администратором.\n\nПричина: {reason}'
    try:
        await telegram_bot_api('sendMessage',{'chat_id':uid,'text':message})
    except Exception as exc:
        raise HTTPException(502,'Telegram не принял сообщение: '+type(exc).__name__)
    async with aiosqlite.connect(DB_PATH,timeout=30) as con:
        await con.execute('UPDATE race_completion_decisions SET telegram_sent=1 WHERE completion_id=? AND place=?',(completion_id,place))
        await con.commit()
    return {'ok':True,'sent':True}


@app.put('/api/admin/race/user')
async def admin_set_race_user(payload:dict,user=Depends(authorized_user)):
    require_admin(user)
    try:
        uid=int(payload.get('telegram_id',0) or 0)
        extra_refs=int(payload.get('extra_referrals',0) or 0)
        extra_points=int(payload.get('extra_points',0) or 0)
    except (TypeError,ValueError):
        raise HTTPException(400,'Проверь Telegram ID, рефералов и очки')
    if uid<=0 or not 0<=extra_refs<=1_000_000 or not 0<=extra_points<=100_000_000:
        raise HTTPException(400,'Значения участника вне допустимого диапазона')
    now=time.time()
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        await con.execute('BEGIN IMMEDIATE')
        cur=await con.execute('SELECT 1 FROM users WHERE user_id=? AND is_active=1',(uid,))
        if not await cur.fetchone():
            await con.rollback()
            raise HTTPException(404,'Активный пользователь не найден')
        await con.execute(
            """INSERT INTO race_participants(user_id,joined_at,extra_referrals,extra_points)
               VALUES(?,?,?,?) ON CONFLICT(user_id) DO UPDATE SET
               extra_referrals=excluded.extra_referrals,extra_points=excluded.extra_points""",
            (uid,now,extra_refs,extra_points)
        )
        await con.commit()
    return {'ok':True,'telegram_id':uid,'extra_referrals':extra_refs,'extra_points':extra_points}


@app.post('/api/admin/giveaways/{giveaway_id}/participants')
async def admin_add_giveaway_participant(giveaway_id:int,payload:dict,user=Depends(authorized_user)):
    require_admin(user)
    try:
        uid=int(payload.get('telegram_id',0) or 0)
        tickets=int(payload.get('tickets',1) or 1)
    except (TypeError,ValueError):
        raise HTTPException(400,'Проверь Telegram ID и количество билетов')
    if uid<=0 or not 1<=tickets<=100000:
        raise HTTPException(400,'Некорректный пользователь или количество билетов')
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        await ensure_giveaway_schema(con)
        await con.execute('BEGIN IMMEDIATE')
        cur=await con.execute(
            "SELECT entry_type,max_tickets_per_user,max_participants,status FROM giveaways WHERE id=?",
            (giveaway_id,)
        )
        giveaway=await cur.fetchone()
        if not giveaway or giveaway[3]!='active':
            await con.rollback()
            raise HTTPException(404,'Активный розыгрыш не найден')
        cur=await con.execute('SELECT 1 FROM users WHERE user_id=?',(uid,))
        if not await cur.fetchone():
            await con.rollback()
            raise HTTPException(404,'Пользователь не найден')
        cur=await con.execute('SELECT ticket_count FROM giveaway_entries WHERE giveaway_id=? AND user_id=?',(giveaway_id,uid))
        existing=await cur.fetchone()
        add_count=1 if giveaway[0]=='free' else tickets
        old_count=int(existing[0] or 0) if existing else 0
        new_count=1 if giveaway[0]=='free' else old_count+add_count
        max_per_user=int(giveaway[1] or 0)
        if max_per_user and new_count>max_per_user:
            await con.rollback()
            raise HTTPException(400,'Превышен лимит билетов на пользователя')
        if not existing and int(giveaway[2] or 0):
            cur=await con.execute('SELECT COUNT(*) FROM giveaway_entries WHERE giveaway_id=?',(giveaway_id,))
            if int((await cur.fetchone())[0] or 0)>=int(giveaway[2]):
                await con.rollback()
                raise HTTPException(409,'Достигнут лимит участников')
        now=time.time()
        await con.execute(
            """INSERT INTO giveaway_entries(giveaway_id,user_id,ticket_count,paid_cents,created_at,updated_at)
               VALUES(?,?,?,0,?,?) ON CONFLICT(giveaway_id,user_id) DO UPDATE SET
               ticket_count=excluded.ticket_count,updated_at=excluded.updated_at""",
            (giveaway_id,uid,new_count,now,now)
        )
        await con.commit()
    return {'ok':True,'giveaway_id':giveaway_id,'telegram_id':uid,'tickets':new_count}


@app.post('/api/admin/giveaways/{giveaway_id}/select-winners')
async def admin_select_giveaway_winners(giveaway_id:int,payload:dict,user=Depends(authorized_user)):
    require_admin(user)
    raw_ids=payload.get('telegram_ids',[])
    if not isinstance(raw_ids,list) or not raw_ids:
        raise HTTPException(400,'Укажи Telegram ID победителя')
    try:
        ids=list(dict.fromkeys(int(x) for x in raw_ids))
    except (TypeError,ValueError):
        raise HTTPException(400,'Некорректный Telegram ID')
    if any(x<=0 for x in ids):
        raise HTTPException(400,'Некорректный Telegram ID')
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        await ensure_giveaway_schema(con)
        await con.execute('BEGIN IMMEDIATE')
        cur=await con.execute(
            """SELECT title,prize_type,prize_name,prize_image_url,prize_value_cents,winner_count,status
               FROM giveaways WHERE id=?""",(giveaway_id,)
        )
        g=await cur.fetchone()
        if not g or g[6]!='active':
            await con.rollback()
            raise HTTPException(404,'Активный розыгрыш не найден')
        if len(ids)>int(g[5] or 1):
            await con.rollback()
            raise HTTPException(400,'Выбрано больше победителей, чем указано в настройках розыгрыша')
        winners=[]
        for place,uid in enumerate(ids,1):
            cur=await con.execute(
                "SELECT ticket_count FROM giveaway_entries WHERE giveaway_id=? AND user_id=? AND ticket_count>0",
                (giveaway_id,uid)
            )
            if not await cur.fetchone():
                await con.rollback()
                raise HTTPException(400,f'Пользователь {uid} не участвует в розыгрыше')
            cur=await con.execute("SELECT display_name FROM app_user_profiles WHERE user_id=?",(uid,))
            profile=await cur.fetchone()
            display=str(profile[0] if profile and profile[0] else f'Игрок {str(uid)[-4:]}')
            await con.execute(
                """INSERT INTO giveaway_winners(giveaway_id,user_id,ticket_number,display_name,prize_name,prize_type,awarded_at)
                   VALUES(?,?,?,?,?,?,?)""",
                (giveaway_id,uid,place,display,str(g[2]),str(g[1]),time.time())
            )
            if str(g[1])=='catalog':
                await con.execute(
                    """INSERT INTO user_inventory(user_id,item_name,item_image,value_cents,status,source)
                       VALUES(?,?,?,?, 'available',?)""",
                    (uid,str(g[2]),str(g[3] or ''),int(g[4] or 0),f'giveaway:{giveaway_id}')
                )
            winners.append({'user_id':uid,'display_name':display,'place':place})
        cur=await con.execute('SELECT COUNT(*) FROM giveaway_entries WHERE giveaway_id=?',(giveaway_id,))
        participants=int((await cur.fetchone())[0] or 0)
        cur=await con.execute('SELECT COALESCE(SUM(ticket_count),0) FROM giveaway_entries WHERE giveaway_id=?',(giveaway_id,))
        tickets=int((await cur.fetchone())[0] or 0)
        result={'participants':participants,'total_tickets':tickets,'winners':winners,'prize_name':g[2],'prize_type':g[1],'manual':True}
        await con.execute(
            "UPDATE giveaways SET status='completed',finished_at=?,result_json=? WHERE id=? AND status='active'",
            (time.time(),json.dumps(result,ensure_ascii=False),giveaway_id)
        )
        await con.commit()
    return {'ok':True,'result':result}


@app.post('/api/admin/tasks/{task_id}/winner')
async def admin_choose_task_giveaway_winner(task_id:int,payload:dict,user=Depends(authorized_user)):
    require_admin(user)
    try:
        uid=int(payload.get('telegram_id',0) or 0)
    except (TypeError,ValueError):
        raise HTTPException(400,'Некорректный Telegram ID')
    if uid<=0:
        raise HTTPException(400,'Укажи Telegram ID победителя')
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        await ensure_task_schema(con)
        await con.commit()
        await con.execute('BEGIN IMMEDIATE')
        cur=await con.execute("SELECT title,reward_cents,task_type,active FROM app_tasks WHERE id=?",(task_id,))
        task=await cur.fetchone()
        if not task or str(task[2] or '')!='giveaway':
            await con.rollback()
            raise HTTPException(404,'Розыгрыш-задание не найден')
        if not int(task[3] or 0):
            await con.rollback()
            raise HTTPException(409,'Этот розыгрыш уже завершён')
        cur=await con.execute('SELECT 1 FROM task_claims WHERE task_id=? AND user_id=?',(task_id,uid))
        if not await cur.fetchone():
            await con.rollback()
            raise HTTPException(400,'Пользователь не участвует в этом розыгрыше')
        cur=await con.execute('SELECT 1 FROM users WHERE user_id=?',(uid,))
        if not await cur.fetchone():
            await con.rollback()
            raise HTTPException(404,'Пользователь не найден')
        await con.execute("""CREATE TABLE IF NOT EXISTS app_task_winners(
            task_id INTEGER PRIMARY KEY,user_id INTEGER NOT NULL,reward_cents INTEGER NOT NULL DEFAULT 0,
            selected_at REAL NOT NULL)""")
        cur=await con.execute('SELECT 1 FROM app_task_winners WHERE task_id=?',(task_id,))
        if await cur.fetchone():
            await con.rollback()
            raise HTTPException(409,'Победитель уже выбран')
        reward=int(task[1] or 0)
        if reward>0:
            await con.execute(
                'UPDATE users SET balance_cents=balance_cents+?,total_earned_cents=total_earned_cents+? WHERE user_id=?',
                (reward,reward,uid)
            )
            await con.execute(
                'INSERT INTO ledger(user_id,amount_cents,reason) VALUES(?,?,?)',
                (uid,reward,f'Приз за розыгрыш-задание #{task_id}')
            )
        await con.execute('INSERT INTO app_task_winners(task_id,user_id,reward_cents,selected_at) VALUES(?,?,?,?)',
                          (task_id,uid,reward,time.time()))
        await con.execute('UPDATE app_tasks SET active=0 WHERE id=?',(task_id,))
        cur=await con.execute('SELECT display_name FROM app_user_profiles WHERE user_id=?',(uid,))
        profile=await cur.fetchone()
        winner_name=str(profile[0] if profile and profile[0] else f'Игрок {str(uid)[-4:]}')
        await con.commit()
    return {'ok':True,'winner':{'user_id':uid,'name':winner_name},'reward_cents':reward}


@app.post('/api/admin/giveaways/{giveaway_id}/finish')
async def admin_finish_giveaway(giveaway_id:int,user=Depends(authorized_user)):
    require_admin(user)
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        await ensure_giveaway_schema(con);await con.execute('BEGIN IMMEDIATE')
        result=await finalize_giveaway(con,giveaway_id)
        if result is None:await con.rollback();raise HTTPException(404,'Активный розыгрыш не найден')
        await con.commit()
    return {'ok':True,'result':result}


@app.patch('/api/admin/giveaways/{giveaway_id}/status')
async def admin_set_giveaway_status(giveaway_id:int,payload:dict,user=Depends(authorized_user)):
    require_admin(user);status=str(payload.get('status',''))
    if status not in ('active','cancelled'):raise HTTPException(400,'Недопустимый статус')
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        await ensure_giveaway_schema(con)
        await con.execute('BEGIN IMMEDIATE')
        cur=await con.execute('SELECT status FROM giveaways WHERE id=?',(giveaway_id,));row=await cur.fetchone()
        if not row:await con.rollback();raise HTTPException(404,'Розыгрыш не найден')
        if row[0]=='completed':await con.rollback();raise HTTPException(409,'Завершённый розыгрыш нельзя включить заново')
        if status=='cancelled' and row[0]=='active':
            cur=await con.execute('SELECT user_id,paid_cents FROM giveaway_entries WHERE giveaway_id=? AND paid_cents>0',(giveaway_id,))
            for uid,amount in await cur.fetchall():
                amount=int(amount or 0)
                if amount>0:
                    await con.execute('UPDATE users SET balance_cents=balance_cents+? WHERE user_id=?',(amount,int(uid)))
                    await con.execute('INSERT INTO ledger(user_id,amount_cents,reason) VALUES(?,?,?)',(int(uid),amount,f'Возврат билетов отменённого розыгрыша #{giveaway_id}'))
            await con.execute('DELETE FROM giveaway_entries WHERE giveaway_id=?',(giveaway_id,))
        await con.execute('UPDATE giveaways SET status=? WHERE id=?',(status,giveaway_id));await con.commit()
    return {'ok':True}


async def giveaway_expiry_worker():
    while True:
        try:
            now=time.time()
            async with aiosqlite.connect(DB_PATH, timeout=30) as con:
                await ensure_giveaway_schema(con)
                cur=await con.execute("SELECT id FROM giveaways WHERE status='active' AND ends_at<=? ORDER BY ends_at LIMIT 50",(now,))
                ids=[int(r[0]) for r in await cur.fetchall()]
                for gid in ids:
                    await con.execute('BEGIN IMMEDIATE')
                    await finalize_giveaway(con,gid)
                    await con.commit()
        except asyncio.CancelledError:raise
        except Exception as exc:print('[JAKONI] giveaway expiry worker:',type(exc).__name__,exc)
        await asyncio.sleep(15)


_giveaway_expiry_task=None

# =========================================================
# CASE BUILDER — persistent custom cases and complete CS2 item catalogue
# =========================================================
_CASE_BUILDER_CATALOG_CACHE = {}
_CASE_BUILDER_CATALOG_AT = 0.0
_CASE_BUILDER_CATALOG_LOCK = asyncio.Lock()

async def ensure_case_builder_schema():
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        await con.execute("""CREATE TABLE IF NOT EXISTS custom_cases (
            id TEXT PRIMARY KEY, payload TEXT NOT NULL, created_at REAL NOT NULL,
            updated_at REAL NOT NULL)""")
        await con.commit()

async def load_custom_cases():
    """Merge persistent admin-created cases into the existing live case list."""
    await ensure_case_builder_schema()
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        cur = await con.execute("SELECT payload FROM custom_cases ORDER BY created_at ASC")
        rows = await cur.fetchall()
    custom = []
    for (raw,) in rows:
        try:
            item = json.loads(raw)
            if isinstance(item, dict) and item.get('id','').startswith('custom_'):
                custom.append(item)
        except Exception:
            continue
    global CASES
    CASES[:] = [c for c in CASES if not str(c.get('id','')).startswith('custom_')]
    CASES.extend(custom)
    return custom

@app.get('/api/admin/case-builder/catalog')
async def admin_case_builder_catalog(category: str = 'all', q: str = '', limit: int = 250, user=Depends(authorized_user)):
    require_admin(user)
    global _CASE_BUILDER_CATALOG_CACHE, _CASE_BUILDER_CATALOG_AT
    now = time.time()
    if not _CASE_BUILDER_CATALOG_CACHE or now - _CASE_BUILDER_CATALOG_AT > IMAGE_CACHE_TTL:
        async with _CASE_BUILDER_CATALOG_LOCK:
            if not _CASE_BUILDER_CATALOG_CACHE or time.time() - _CASE_BUILDER_CATALOG_AT > IMAGE_CACHE_TTL:
                feeds = {
                    'skins': 'skins.json', 'stickers': 'stickers.json', 'agents': 'agents.json',
                    'knives_gloves': 'skins.json', 'patches': 'patches.json',
                    'collectibles': 'collectibles.json'
                }
                merged = {}
                timeout = aiohttp.ClientTimeout(total=90, connect=12, sock_read=30)
                async with aiohttp.ClientSession(timeout=timeout, headers={'User-Agent':'JAKONI-UP/CaseBuilder'}) as session:
                    for cat, filename in feeds.items():
                        if cat in ('skins','knives_gloves') and filename == 'skins.json' and 'skins' in merged:
                            continue
                        url = f'https://raw.githubusercontent.com/ByMykel/CSGO-API/main/public/api/en/{filename}'
                        try:
                            async with session.get(url) as resp:
                                if resp.status != 200: continue
                                payload = await resp.json(content_type=None)
                            if not isinstance(payload, list): continue
                            for row in payload:
                                if not isinstance(row, dict): continue
                                name = str(row.get('market_hash_name') or row.get('name') or '').strip()
                                image = str(row.get('image') or '').strip()
                                if not name or not image.startswith('https://'): continue
                                rarity = row.get('rarity') or {}
                                if isinstance(rarity, dict): rarity = rarity.get('name','')
                                kind = cat
                                if cat == 'skins':
                                    weapon = row.get('weapon') or {}
                                    wname = str(weapon.get('name') if isinstance(weapon,dict) else weapon)
                                    if 'knife' in wname.lower() or 'glove' in wname.lower(): kind='knives_gloves'
                                    else: kind='skins'
                                merged.setdefault(kind, []).append({
                                    'id':str(row.get('id') or normalize_skin_image_name(name)),
                                    'name':name, 'image':image, 'rarity':str(rarity or ''),
                                    'kind':kind
                                })
                        except Exception as exc:
                            print(f'[CASE_BUILDER_CATALOG] {filename}: {type(exc).__name__}: {exc}')
                for key in ('skins','knives_gloves','stickers','agents','patches','collectibles'):
                    merged.setdefault(key, [])
                _CASE_BUILDER_CATALOG_CACHE = merged
                _CASE_BUILDER_CATALOG_AT = time.time()
                # Populate shared image map so selected agents/stickers resolve
                # identically in case detail, roulette and drop feed.
                for records in merged.values():
                    for row in records:
                        k = normalize_skin_image_name(row['name'])
                        if k: _catalog_images[k] = row['image']
    allowed = {'all':None,'skins':'skins','knives_gloves':'knives_gloves','stickers':'stickers','agents':'agents','patches':'patches','collectibles':'collectibles'}
    selected = allowed.get(category, None)
    records = []
    for key, items in _CASE_BUILDER_CATALOG_CACHE.items():
        if selected and key != selected: continue
        records.extend(items)
    query = normalize_skin_image_name(q)
    if query:
        records = [x for x in records if query in normalize_skin_image_name(x['name'])]
    records.sort(key=lambda x:x['name'].casefold())
    limit = max(1,min(500,int(limit or 250)))
    return {'items':records[:limit], 'total':len(records), 'categories':{k:len(v) for k,v in _CASE_BUILDER_CATALOG_CACHE.items()}}

@app.get('/api/admin/case-builder/cases')
async def admin_case_builder_cases(user=Depends(authorized_user)):
    require_admin(user)
    custom = await load_custom_cases()
    builtins = [dict(c, builtin=True) for c in CASES if not str(c.get('id','')).startswith('custom_')]
    return {'cases':builtins + [dict(c, builtin=False) for c in custom]}

@app.post('/api/admin/case-builder/cases')
async def admin_case_builder_save(payload: dict, user=Depends(authorized_user)):
    require_admin(user)
    await ensure_case_builder_schema()
    case_id = str(payload.get('id') or '').strip()
    if not case_id:
        case_id = 'custom_' + secrets.token_hex(6)
    builtin_ids = {str(c.get('id')) for c in _CASES_BASELINE}
    if case_id not in builtin_ids and not re.fullmatch(r'custom_[a-f0-9]{6,24}',case_id):
        raise HTTPException(400,'Некорректный ID кейса')
    name = re.sub(r'\s+',' ',str(payload.get('name') or '').strip())[:64]
    if not name: raise HTTPException(400,'Укажи название кейса')
    try:
        price = int(payload.get('price_cents',0))
    except Exception: raise HTTPException(400,'Некорректная цена')
    if not 0 <= price <= 100000000: raise HTTPException(400,'Цена вне допустимого диапазона')
    incoming = payload.get('items')
    if not isinstance(incoming,list) or not incoming: raise HTTPException(400,'Добавь хотя бы один предмет')
    items=[]
    for row in incoming[:300]:
        if not isinstance(row,dict): continue
        item_name=str(row.get('name') or '').strip()[:180]
        kind=str(row.get('kind') or 'Other')[:32]
        value=int(row.get('value_cents') or 0)
        if not item_name or value < 0: continue
        # The catalog item ID/name is retained exactly; this is also the resolver key.
        items.append((item_name,kind,value,value))
    if not items: raise HTTPException(400,'Нет корректных предметов')
    cover = str(payload.get('case_image_url') or '').strip()[:1000]
    if cover and not (cover.startswith('https://') or cover.startswith('/static/')):
        raise HTTPException(400,'Обложка должна быть HTTPS-ссылкой или локальным файлом')
    previous = next((c for c in _CASES_BASELINE if c['id']==case_id), {})
    try: display_order = max(1, min(999, int(payload.get('display_order', previous.get('display_order', 999)))))
    except Exception: display_order = int(previous.get('display_order', 999) or 999)
    border_style = str(payload.get('border_style', previous.get('border_style', 'purple')))
    if border_style not in ('none','purple','red','green','orange','blue'): border_style = 'purple'
    case = {'id':case_id,'name':name.upper(),'emoji':str(payload.get('emoji') or previous.get('emoji') or '🎁'),
            'case_market_name':str(previous.get('case_market_name') or ''),
            'case_image_url':cover or previous.get('case_image_url',''),
            'price':price,'lo':min(x[2] for x in items),
            'hi':max(x[3] for x in items),'color':str(payload.get('color') or previous.get('color') or '#8065ff')[:16],
            'display_order':display_order, 'is_hit':bool(payload.get('is_hit', previous.get('is_hit', False))),
            'border_style':border_style,
            'items':items,'is_custom':case_id.startswith('custom_')}
    now=time.time()
    async with aiosqlite.connect(DB_PATH,timeout=30) as con:
        await con.execute('INSERT INTO custom_cases(id,payload,created_at,updated_at) VALUES(?,?,?,?) ON CONFLICT(id) DO UPDATE SET payload=excluded.payload,updated_at=excluded.updated_at',
                          (case_id,json.dumps(case,ensure_ascii=False),now,now))
        await con.commit()
    await load_custom_cases()
    return {'ok':True,'case':case}

@app.delete('/api/admin/case-builder/cases/{case_id}')
async def admin_case_builder_delete(case_id: str, user=Depends(authorized_user)):
    require_admin(user)
    if not case_id.startswith('custom_'): raise HTTPException(400,'Стандартные кейсы нельзя удалить')
    async with aiosqlite.connect(DB_PATH,timeout=30) as con:
        await con.execute('DELETE FROM custom_cases WHERE id=?',(case_id,))
        await con.commit()
    await load_custom_cases()
    return {'ok':True}

@app.post('/api/admin/case-builder/upload-cover')
async def admin_case_builder_upload_cover(payload: dict, user=Depends(authorized_user)):
    require_admin(user)
    data=str(payload.get('data') or '')
    if ',' in data: data=data.split(',',1)[1]
    try: raw=base64.b64decode(data,validate=True)
    except Exception: raise HTTPException(400,'Некорректное изображение')
    if len(raw)>5*1024*1024: raise HTTPException(413,'Максимальный размер обложки — 5 МБ')
    ext=str(payload.get('ext') or 'png').lower()
    if ext not in ('png','jpg','jpeg','webp'): raise HTTPException(400,'Формат: PNG, JPG или WEBP')
    folder=WEB_DIR/'assets'/'cases'/'custom'
    folder.mkdir(parents=True,exist_ok=True)
    filename='case-'+secrets.token_hex(8)+'.'+('jpg' if ext=='jpeg' else ext)
    (folder/filename).write_bytes(raw)
    return {'ok':True,'url':'/static/assets/cases/custom/'+filename}

@app.get('/api/admin/case-builder/image-check')
async def admin_case_builder_image_check(name: str, user=Depends(authorized_user)):
    require_admin(user)
    url=await get_catalog_image(name)
    return {'name':name,'image_url':url,'found':bool(url)}


@app.on_event('startup')
async def start_giveaway_expiry_worker():
    global _giveaway_expiry_task
    if _giveaway_expiry_task is None or _giveaway_expiry_task.done():
        _giveaway_expiry_task=asyncio.create_task(giveaway_expiry_worker())

# =========================================================
# JAKONI UP — NEW ECONOMY FEATURES (additive, SQLite-safe)
# =========================================================

FEATURE_DEFAULTS = {
    'market_markup_min_pct': 10,
    'market_markup_max_pct': 25,
    'market_slots': 8,
    'market_cheap_weight': 65,
    'market_mid_weight': 30,
    'market_expensive_weight': 5,
    'market_item_names': [],
    'market_premium_slot_stock_min': 4,
    'market_premium_slot_stock_max': 10,
    'market_cheap_stock_min': 15,
    'market_cheap_stock_max': 30,
    'market_mid_stock_min': 4,
    'market_mid_stock_max': 10,
    'market_expensive_stock_min': 1,
    'market_expensive_stock_max': 2,
    'premium_stars': 350,
    'premium_plus_stars': 500,
    'premium_bonus_cents': 5000,
    'premium_plus_bonus_cents': 8000,
    'market_hunter_stars': 15,
    'free_reset_stars': 5,
    'daily_reset_stars': 5,
    'safe_cashback_percent': 5,
    'safe_cashback_mode': 'loss',
    'safe_min_open_cents': 3000,
    'safe_price_factor': 0.55,
}


def _feature_json(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'))


async def feature_settings(con=None):
    own = con is None
    if own:
        con = await aiosqlite.connect(DB_PATH, timeout=30)
    try:
        cur = await con.execute('SELECT setting_key, setting_value FROM app_feature_settings')
        rows = await cur.fetchall()
        result = dict(FEATURE_DEFAULTS)
        for key, raw in rows:
            try:
                result[key] = json.loads(raw)
            except Exception:
                pass
        return result
    finally:
        if own:
            await con.close()


async def ensure_feature_schema(con):
    await con.execute('''CREATE TABLE IF NOT EXISTS app_feature_settings (
        setting_key TEXT PRIMARY KEY, setting_value TEXT NOT NULL, updated_at REAL NOT NULL DEFAULT 0,
        updated_by INTEGER NOT NULL DEFAULT 0)''')
    await con.execute('''CREATE TABLE IF NOT EXISTS app_subscriptions (
        user_id INTEGER PRIMARY KEY, tier TEXT NOT NULL DEFAULT '', expires_at REAL NOT NULL DEFAULT 0,
        updated_at REAL NOT NULL DEFAULT 0)''')
    await con.execute('''CREATE TABLE IF NOT EXISTS app_market_hunters (
        user_id INTEGER PRIMARY KEY, expires_at REAL NOT NULL DEFAULT 0, updated_at REAL NOT NULL DEFAULT 0)''')
    await con.execute('''CREATE TABLE IF NOT EXISTS app_bot_market_state (
        id INTEGER PRIMARY KEY CHECK(id=1), cycle_id TEXT NOT NULL DEFAULT '', starts_at REAL NOT NULL DEFAULT 0,
        ends_at REAL NOT NULL DEFAULT 0, preview_cycle_id TEXT NOT NULL DEFAULT '', preview_json TEXT NOT NULL DEFAULT '[]',
        preview_sent_cycle_id TEXT NOT NULL DEFAULT '')''')
    await con.execute('INSERT OR IGNORE INTO app_bot_market_state(id) VALUES(1)')
    await con.execute('''CREATE TABLE IF NOT EXISTS app_bot_market_lots (
        id INTEGER PRIMARY KEY AUTOINCREMENT, cycle_id TEXT NOT NULL, slot INTEGER NOT NULL,
        market_hash_name TEXT NOT NULL, display_name TEXT NOT NULL, image_url TEXT NOT NULL DEFAULT '',
        base_value_cents INTEGER NOT NULL, price_cents INTEGER NOT NULL, stock INTEGER NOT NULL,
        initial_stock INTEGER NOT NULL, category TEXT NOT NULL DEFAULT 'mid', premium_only INTEGER NOT NULL DEFAULT 0,
        created_at REAL NOT NULL, UNIQUE(cycle_id,slot))''')
    await con.execute('CREATE INDEX IF NOT EXISTS idx_bot_market_cycle ON app_bot_market_lots(cycle_id,slot)')
    await con.execute('''CREATE TABLE IF NOT EXISTS app_feature_payments (
        id INTEGER PRIMARY KEY AUTOINCREMENT, payload TEXT NOT NULL UNIQUE, user_id INTEGER NOT NULL,
        product_type TEXT NOT NULL, stars INTEGER NOT NULL, metadata_json TEXT NOT NULL DEFAULT '{}',
        status TEXT NOT NULL DEFAULT 'pending', telegram_charge_id TEXT NOT NULL DEFAULT '',
        provider_charge_id TEXT NOT NULL DEFAULT '', created_at REAL NOT NULL, paid_at REAL NOT NULL DEFAULT 0,
        result_json TEXT NOT NULL DEFAULT '{}')''')
    await con.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_feature_charge ON app_feature_payments(telegram_charge_id) WHERE telegram_charge_id<>''")
    await con.execute('''CREATE TABLE IF NOT EXISTS app_feature_daily_claims (
        user_id INTEGER NOT NULL, claim_type TEXT NOT NULL, claim_date TEXT NOT NULL,
        claimed_at REAL NOT NULL, item_id INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY(user_id,claim_type,claim_date))''')
    await con.execute('''CREATE TABLE IF NOT EXISTS app_free_case_claims (
        user_id INTEGER PRIMARY KEY, claimed_at REAL NOT NULL)''')
    await con.execute('''CREATE TABLE IF NOT EXISTS app_safe_balances (
        user_id INTEGER PRIMARY KEY, balance_cents INTEGER NOT NULL DEFAULT 0, updated_at REAL NOT NULL DEFAULT 0)''')
    await con.execute('''CREATE TABLE IF NOT EXISTS app_referral_wallets (user_id INTEGER PRIMARY KEY, balance_cents INTEGER NOT NULL DEFAULT 0, earned_cents INTEGER NOT NULL DEFAULT 0, withdrawn_cents INTEGER NOT NULL DEFAULT 0, updated_at REAL NOT NULL DEFAULT 0)''')
    await con.execute('''CREATE TABLE IF NOT EXISTS app_referral_deposit_rewards (payment_payload TEXT PRIMARY KEY, referrer_id INTEGER NOT NULL, referred_user_id INTEGER NOT NULL, deposit_cents INTEGER NOT NULL, reward_cents INTEGER NOT NULL, created_at REAL NOT NULL)''')
    await con.execute('''CREATE TABLE IF NOT EXISTS app_referral_wallet_transactions (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, kind TEXT NOT NULL, amount_cents INTEGER NOT NULL, referred_user_id INTEGER NOT NULL DEFAULT 0, payment_payload TEXT NOT NULL DEFAULT '', created_at REAL NOT NULL)''')
    await con.execute('CREATE INDEX IF NOT EXISTS idx_ref_wallet_tx_user ON app_referral_wallet_transactions(user_id, id DESC)')
    await con.execute('''CREATE TABLE IF NOT EXISTS app_market_notifications (
        cycle_id TEXT NOT NULL, user_id INTEGER NOT NULL, sent_at REAL NOT NULL,
        PRIMARY KEY(cycle_id,user_id))''')
    # Seed defaults once. Existing admin values are never overwritten.
    for key, value in FEATURE_DEFAULTS.items():
        await con.execute('INSERT OR IGNORE INTO app_feature_settings(setting_key,setting_value,updated_at) VALUES(?,?,?)',
                          (key, _feature_json(value), time.time()))


async def _market_catalog_rows(con):
    cur = await con.execute('''SELECT market_hash_name,display_name,image_url,price_cents
        FROM upgrade_catalog WHERE price_cents BETWEEN 400 AND 1000000
        AND market_hash_name NOT LIKE 'DOTA2::%' ORDER BY price_cents''')
    return await cur.fetchall()


def _market_category(price):
    if price <= 5000:
        return 'cheap'
    if price <= 30000:
        return 'mid'
    return 'expensive'


def _build_market_lot_rows(rows, settings, cycle_id, now):
    if not rows:
        return []
    allow = settings.get('market_item_names') or []
    if allow:
        allow_set = {str(x).strip().casefold() for x in allow if str(x).strip()}
        filtered = [r for r in rows if str(r[0]).casefold() in allow_set or str(r[1]).casefold() in allow_set]
        if filtered:
            rows = filtered
    cheap = [r for r in rows if _market_category(int(r[3])) == 'cheap']
    mid = [r for r in rows if _market_category(int(r[3])) == 'mid']
    expensive = [r for r in rows if _market_category(int(r[3])) == 'expensive']
    if not mid:
        mid = sorted(rows, key=lambda r: abs(int(r[3]) - 15000))
    if not cheap:
        cheap = sorted(rows, key=lambda r: int(r[3]))
    if not expensive:
        expensive = sorted(rows, key=lambda r: int(r[3]), reverse=True)
    chosen = []
    used = set()
    # Exclusive first slot: the highest-priced available lot, reserved for Premium+.
    # This guarantees the Premium+ slot is the premium/high-value offer, not a cheap skin.
    first = max(rows, key=lambda r: int(r[3]))
    chosen.append((first, True, 'mid'))
    used.add(first[0])
    slots = max(4, min(16, int(settings.get('market_slots', 8))))
    for _ in range(slots - 1):
        weights = [max(0,int(settings.get('market_cheap_weight',65))), max(0,int(settings.get('market_mid_weight',30))), max(0,int(settings.get('market_expensive_weight',5)))]
        total_weight = sum(weights) or 100
        roll = secrets.randbelow(total_weight)
        pool, category = (cheap, 'cheap') if roll < weights[0] else ((mid, 'mid') if roll < weights[0]+weights[1] else (expensive, 'expensive'))
        available = [r for r in pool if r[0] not in used]
        if not available:
            available = [r for r in rows if r[0] not in used]
        if not available:
            break
        item = secrets.choice(available)
        used.add(item[0])
        chosen.append((item, False, category))
    output = []
    for slot, (row, premium_only, category) in enumerate(chosen):
        markup = random.randint(int(settings['market_markup_min_pct']), int(settings['market_markup_max_pct']))
        base = int(row[3])
        price = max(1, int(round(base * (100 + markup) / 100 * 1.20)))  # requested additional +20% bot-market markup
        if premium_only:
            stock = random.randint(int(settings['market_premium_slot_stock_min']), int(settings['market_premium_slot_stock_max']))
        elif category == 'cheap':
            stock = random.randint(int(settings['market_cheap_stock_min']), int(settings['market_cheap_stock_max']))
        elif category == 'expensive':
            stock = random.randint(int(settings['market_expensive_stock_min']), int(settings['market_expensive_stock_max']))
        else:
            stock = random.randint(int(settings['market_mid_stock_min']), int(settings['market_mid_stock_max']))
        output.append({'cycle_id': cycle_id, 'slot': slot, 'market_hash_name': str(row[0]),
            'display_name': str(row[1] or row[0]), 'image_url': str(row[2] or ''),
            'base_value_cents': base, 'price_cents': price, 'stock': stock,
            'initial_stock': stock, 'category': category, 'premium_only': int(premium_only), 'created_at': now})
    return output


async def _ensure_bot_market_cycle(con, force=False):
    now = time.time()
    boundary = (int(now // 14400) + 1) * 14400
    cur = await con.execute('SELECT cycle_id,starts_at,ends_at,preview_cycle_id,preview_json FROM app_bot_market_state WHERE id=1')
    state = await cur.fetchone()
    if state and not force and state[0] and float(state[2]) > now:
        return str(state[0]), float(state[1]), float(state[2])
    cycle_id = str(int(now // 14400))
    if force:
        cycle_id += '-r' + str(int(now))
    settings = await feature_settings(con)
    rows = await _market_catalog_rows(con)
    preview = []
    if state and state[3] and state[3] == cycle_id:
        try:
            preview = json.loads(state[4] or '[]')
        except Exception:
            preview = []
    if not preview:
        preview = _build_market_lot_rows(rows, settings, cycle_id, now)
    if not preview:
        print('[JAKONI] bot market not generated: upgrade_catalog is empty')
        return '', now, boundary
    await con.execute('DELETE FROM app_bot_market_lots')
    await con.executemany('''INSERT INTO app_bot_market_lots(cycle_id,slot,market_hash_name,display_name,image_url,
        base_value_cents,price_cents,stock,initial_stock,category,premium_only,created_at)
        VALUES(:cycle_id,:slot,:market_hash_name,:display_name,:image_url,:base_value_cents,:price_cents,:stock,:initial_stock,:category,:premium_only,:created_at)''', preview)
    await con.execute('''UPDATE app_bot_market_state SET cycle_id=?,starts_at=?,ends_at=?,preview_cycle_id='',preview_json='[]'
        WHERE id=1''', (cycle_id, now, boundary))
    return cycle_id, now, boundary


async def _market_preview_and_notify(con):
    now = time.time()
    cur = await con.execute('SELECT cycle_id,ends_at,preview_cycle_id,preview_json,preview_sent_cycle_id FROM app_bot_market_state WHERE id=1')
    state = await cur.fetchone()
    if not state or not state[0] or float(state[1]) - now > 180 or float(state[1]) <= now:
        return []
    next_cycle = str(int(float(state[1]) // 14400))
    if state[2] != next_cycle:
        rows = await _market_catalog_rows(con)
        settings = await feature_settings(con)
        preview = _build_market_lot_rows(rows, settings, next_cycle, now)
        await con.execute('UPDATE app_bot_market_state SET preview_cycle_id=?,preview_json=? WHERE id=1',
                          (next_cycle, _feature_json(preview)))
    else:
        try:
            preview = json.loads(state[3] or '[]')
        except Exception:
            preview = []
    if state[4] == next_cycle:
        return []
    cur = await con.execute("""SELECT s.user_id FROM app_subscriptions s
        LEFT JOIN app_market_hunters h ON h.user_id=s.user_id
        WHERE ((s.tier='premium_plus' AND s.expires_at>?) OR h.expires_at>?)
          AND COALESCE((SELECT reminders_enabled FROM user_settings us WHERE us.user_id=s.user_id),1)=1
        UNION SELECT h.user_id FROM app_market_hunters h
          WHERE h.expires_at>? AND COALESCE((SELECT reminders_enabled FROM user_settings us WHERE us.user_id=h.user_id),1)=1""", (now, now, now))
    users = [int(r[0]) for r in await cur.fetchall()]
    await con.execute('UPDATE app_bot_market_state SET preview_sent_cycle_id=? WHERE id=1', (next_cycle,))
    teaser = [x for x in preview if x.get('category') in ('mid','expensive')][:3]
    teaser_text = '\n'.join('• ' + str(x.get('display_name','Предмет')) + ' — ' + f'{int(x.get("price_cents",0))/100:.2f} 🌑' for x in teaser)
    if not teaser_text:
        teaser_text = 'В следующем завозе появятся новые ограниченные лоты.'
    pending = []
    for uid in users:
        cur = await con.execute('INSERT OR IGNORE INTO app_market_notifications(cycle_id,user_id,sent_at) VALUES(?,?,?)', (next_cycle, uid, now))
        if cur.rowcount == 1:
            pending.append((uid, '⏳ Через 3 минуты обновится Маркет бота!\n\nПредстоящие предметы:\n' + teaser_text))
    return pending


async def apply_bot_market_price_increase_once(con):
    """Apply the requested +20% to already-published lots exactly once."""
    await con.execute("CREATE TABLE IF NOT EXISTS app_local_migrations (migration_key TEXT PRIMARY KEY, applied_at REAL NOT NULL)")
    cur=await con.execute("SELECT 1 FROM app_local_migrations WHERE migration_key='bot_market_plus_20_percent_v1'")
    if await cur.fetchone():
        return False
    await con.execute("UPDATE app_bot_market_lots SET price_cents=CAST(ROUND(price_cents*1.20) AS INTEGER)")
    cur=await con.execute("SELECT id,preview_json FROM app_bot_market_state WHERE id=1")
    state=await cur.fetchone()
    if state:
        try:
            preview=json.loads(state[1] or '[]')
            for lot in preview:
                if isinstance(lot,dict) and 'price_cents' in lot:
                    lot['price_cents']=int(round(int(lot.get('price_cents') or 0)*1.20))
            await con.execute('UPDATE app_bot_market_state SET preview_json=? WHERE id=1',(json.dumps(preview,ensure_ascii=False),))
        except Exception as exc:
            print('[JAKONI_MARKET_PRICE_MIGRATION] preview skipped:',type(exc).__name__)
    await con.execute("INSERT INTO app_local_migrations(migration_key,applied_at) VALUES('bot_market_plus_20_percent_v1',?)",(time.time(),))
    print('[JAKONI_MARKET_PRICE] applied additional +20% to existing lots')
    return True


async def ensure_race_completion_schema(con):
    await con.execute("""CREATE TABLE IF NOT EXISTS race_completions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        started_at REAL NOT NULL,
        ended_at REAL NOT NULL,
        winners_json TEXT NOT NULL DEFAULT '[]',
        status TEXT NOT NULL DEFAULT 'pending',
        created_at REAL NOT NULL,
        UNIQUE(started_at)
    )""")
    await con.execute("""CREATE TABLE IF NOT EXISTS race_completion_decisions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        completion_id INTEGER NOT NULL,
        place INTEGER NOT NULL,
        user_id INTEGER NOT NULL,
        action TEXT NOT NULL,
        reason TEXT NOT NULL DEFAULT '',
        decided_at REAL NOT NULL,
        telegram_sent INTEGER NOT NULL DEFAULT 0,
        UNIQUE(completion_id, place)
    )""")


async def finalize_expired_referral_race(con, now=None):
    """Freeze the final leaderboard exactly once when the seven-day race expires."""
    now = float(now or time.time())
    await ensure_race_completion_schema(con)
    cur = await con.execute('SELECT started_at,ends_at,active FROM race_settings WHERE id=1')
    cfg = await cur.fetchone()
    if not cfg or not float(cfg[0] or 0) or not float(cfg[1] or 0) or now < float(cfg[1]):
        return None
    started_at, ends_at = float(cfg[0]), float(cfg[1])
    cur = await con.execute('SELECT id FROM race_completions WHERE started_at=?', (started_at,))
    if await cur.fetchone():
        if int(cfg[2] or 0):
            await con.execute('UPDATE race_settings SET active=0 WHERE id=1')
        return None
    cur = await con.execute("""SELECT rp.user_id,
        COALESCE(NULLIF(p.display_name,''),NULLIF(p.username,''),'Участник'),
        COALESCE(p.username,''), COUNT(r.user_id) + COALESCE(rp.extra_referrals,0) AS refs,
        (COUNT(r.user_id)+COALESCE(rp.extra_referrals,0))*100+COALESCE(rp.extra_points,0) AS points
        FROM race_participants rp
        JOIN users u ON u.user_id=rp.user_id AND u.is_active=1
        LEFT JOIN app_user_profiles p ON p.user_id=rp.user_id
        LEFT JOIN users r ON r.referrer_id=rp.user_id AND r.is_active=1
          AND EXISTS (SELECT 1 FROM app_user_profiles rprof WHERE rprof.user_id=r.user_id AND rprof.last_seen_at>=?)
          AND CAST(strftime('%s',r.created_at) AS INTEGER)<=?
          AND CAST(strftime('%s',r.created_at) AS INTEGER)>=MAX(?,CAST(rp.joined_at AS INTEGER))
        GROUP BY rp.user_id,p.display_name,p.username,rp.extra_referrals,rp.extra_points
        ORDER BY refs DESC, points DESC, rp.joined_at ASC LIMIT 10""", (now - 3*86400, int(ends_at), int(started_at)))
    rows = await cur.fetchall()
    cur = await con.execute('SELECT place,reward_cents,prize_type,skin_name,skin_image_url FROM race_prizes ORDER BY place')
    prize_map = {int(r[0]): r for r in await cur.fetchall()}
    winners=[]
    for place,row in enumerate(rows,1):
        prize=prize_map.get(place,(place,0,'coins','',''))
        winners.append({'place':place,'user_id':int(row[0]),'name':str(row[1] or 'Участник'),
            'username':str(row[2] or ''),'referrals':int(row[3] or 0),'points':int(row[4] or 0),
            'reward_cents':int(prize[1] or 0),'prize_type':str(prize[2] or 'coins'),
            'skin_name':str(prize[3] or ''),'skin_image_url':str(prize[4] or '')})
    await con.execute('INSERT INTO race_completions(started_at,ended_at,winners_json,status,created_at) VALUES(?,?,?,\'pending\',?)',
        (started_at, now, json.dumps(winners,ensure_ascii=False), now))
    await con.execute('UPDATE race_settings SET active=0 WHERE id=1')
    print(f'[JAKONI_RACE_FINISHED] started_at={started_at} winners={len(winners)}')
    return winners


async def bot_market_worker():
    while True:
        try:
            async with aiosqlite.connect(DB_PATH, timeout=30) as con:
                await ensure_feature_schema(con)
                await ensure_race_completion_schema(con)
                await con.commit()
                await con.execute('BEGIN IMMEDIATE')
                await finalize_expired_referral_race(con)
                await apply_bot_market_price_increase_once(con)
                await _ensure_bot_market_cycle(con)
                pending_notifications = await _market_preview_and_notify(con)
                await con.commit()
            for uid, message_text in pending_notifications:
                try:
                    await telegram_bot_api('sendMessage', {'chat_id': uid, 'text': message_text,
                        'reply_markup': {'inline_keyboard': [[{'text': 'Открыть JAKONI UP', 'url': f'https://t.me/{BOT_USERNAME}?startapp=marketbot'}]]}})
                except Exception as exc:
                    print('[JAKONI] market teaser send failed:', uid, type(exc).__name__)
                    # Remove only the failed recipient marker and reopen this cycle for retry.
                    try:
                        async with aiosqlite.connect(DB_PATH, timeout=30) as retry_con:
                            cur = await retry_con.execute('SELECT ends_at FROM app_bot_market_state WHERE id=1')
                            end_row = await cur.fetchone()
                            retry_cycle = str(int(float(end_row[0]) // 14400)) if end_row else ''
                            if retry_cycle:
                                await retry_con.execute('DELETE FROM app_market_notifications WHERE cycle_id=? AND user_id=?', (retry_cycle, uid))
                                await retry_con.execute('UPDATE app_bot_market_state SET preview_sent_cycle_id='' WHERE id=1')
                                await retry_con.commit()
                    except Exception:
                        pass
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            print('[JAKONI] bot market worker:', type(exc).__name__, exc)
        await asyncio.sleep(20)


_feature_market_task = None



# =========================================================
# CASE BUILDER — persistent custom cases and complete CS2 item catalogue
# =========================================================
_CASE_BUILDER_CATALOG_CACHE = {}
_CASE_BUILDER_CATALOG_AT = 0.0
_CASE_BUILDER_CATALOG_LOCK = asyncio.Lock()

async def ensure_case_builder_schema():
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        await con.execute("""CREATE TABLE IF NOT EXISTS custom_cases (
            id TEXT PRIMARY KEY, payload TEXT NOT NULL, created_at REAL NOT NULL,
            updated_at REAL NOT NULL)""")
        await con.commit()

async def load_custom_cases():
    """Restore saved built-in edits and custom cases, preserving admin display order."""
    await ensure_case_builder_schema()
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        cur = await con.execute("SELECT payload FROM custom_cases ORDER BY created_at ASC")
        rows = await cur.fetchall()
    saved = {}
    custom = []
    for (raw,) in rows:
        try:
            item = json.loads(raw)
            if isinstance(item, dict) and item.get('id'):
                saved[str(item['id'])] = item
                if str(item['id']).startswith('custom_'):
                    custom.append(item)
        except Exception:
            continue
    global CASES
    base = copy.deepcopy(_CASES_BASELINE)
    for case in base:
        saved_case = saved.get(str(case.get('id')))
        if saved_case:
            case.update(saved_case)
    for index, case in enumerate(base, 1):
        case.setdefault('display_order', index * 10)
        case.setdefault('is_hit', False)
        case.setdefault('border_style', 'purple')
    for index, case in enumerate(custom, len(base) + 1):
        case.setdefault('display_order', index * 10)
        case.setdefault('is_hit', False)
        case.setdefault('border_style', 'purple')
    CASES[:] = sorted(base + custom, key=lambda c: (int(c.get('display_order',999) or 999), 0 if not str(c.get('id','')).startswith('custom_') else 1))
    return custom

@app.get('/api/admin/case-builder/catalog')
async def admin_case_builder_catalog(category: str = 'all', q: str = '', limit: int = 250, user=Depends(authorized_user)):
    require_admin(user)
    global _CASE_BUILDER_CATALOG_CACHE, _CASE_BUILDER_CATALOG_AT
    now = time.time()
    if not _CASE_BUILDER_CATALOG_CACHE or now - _CASE_BUILDER_CATALOG_AT > IMAGE_CACHE_TTL:
        async with _CASE_BUILDER_CATALOG_LOCK:
            if not _CASE_BUILDER_CATALOG_CACHE or time.time() - _CASE_BUILDER_CATALOG_AT > IMAGE_CACHE_TTL:
                feeds = {
                    'skins': 'skins.json', 'stickers': 'stickers.json', 'agents': 'agents.json',
                    'knives_gloves': 'skins.json', 'patches': 'patches.json',
                    'collectibles': 'collectibles.json'
                }
                merged = {}
                timeout = aiohttp.ClientTimeout(total=90, connect=12, sock_read=30)
                async with aiohttp.ClientSession(timeout=timeout, headers={'User-Agent':'JAKONI-UP/CaseBuilder'}) as session:
                    for cat, filename in feeds.items():
                        if cat in ('skins','knives_gloves') and filename == 'skins.json' and 'skins' in merged:
                            continue
                        url = f'https://raw.githubusercontent.com/ByMykel/CSGO-API/main/public/api/en/{filename}'
                        try:
                            async with session.get(url) as resp:
                                if resp.status != 200: continue
                                payload = await resp.json(content_type=None)
                            if not isinstance(payload, list): continue
                            for row in payload:
                                if not isinstance(row, dict): continue
                                name = str(row.get('market_hash_name') or row.get('name') or '').strip()
                                image = str(row.get('image') or '').strip()
                                if not name or not image.startswith('https://'): continue
                                rarity = row.get('rarity') or {}
                                if isinstance(rarity, dict): rarity = rarity.get('name','')
                                kind = cat
                                if cat == 'skins':
                                    weapon = row.get('weapon') or {}
                                    wname = str(weapon.get('name') if isinstance(weapon,dict) else weapon)
                                    if 'knife' in wname.lower() or 'glove' in wname.lower(): kind='knives_gloves'
                                    else: kind='skins'
                                merged.setdefault(kind, []).append({
                                    'id':str(row.get('id') or normalize_skin_image_name(name)),
                                    'name':name, 'image':image, 'rarity':str(rarity or ''),
                                    'kind':kind
                                })
                        except Exception as exc:
                            print(f'[CASE_BUILDER_CATALOG] {filename}: {type(exc).__name__}: {exc}')
                for key in ('skins','knives_gloves','stickers','agents','patches','collectibles'):
                    merged.setdefault(key, [])
                _CASE_BUILDER_CATALOG_CACHE = merged
                _CASE_BUILDER_CATALOG_AT = time.time()
                # Populate shared image map so selected agents/stickers resolve
                # identically in case detail, roulette and drop feed.
                for records in merged.values():
                    for row in records:
                        k = normalize_skin_image_name(row['name'])
                        if k: _catalog_images[k] = row['image']
    allowed = {'all':None,'skins':'skins','knives_gloves':'knives_gloves','stickers':'stickers','agents':'agents','patches':'patches','collectibles':'collectibles'}
    selected = allowed.get(category, None)
    records = []
    for key, items in _CASE_BUILDER_CATALOG_CACHE.items():
        if selected and key != selected: continue
        records.extend(items)
    query = normalize_skin_image_name(q)
    if query:
        records = [x for x in records if query in normalize_skin_image_name(x['name'])]
    records.sort(key=lambda x:x['name'].casefold())
    limit = max(1,min(500,int(limit or 250)))
    return {'items':records[:limit], 'total':len(records), 'categories':{k:len(v) for k,v in _CASE_BUILDER_CATALOG_CACHE.items()}}

@app.get('/api/admin/case-builder/cases')
async def admin_case_builder_cases(user=Depends(authorized_user)):
    require_admin(user)
    custom = await load_custom_cases()
    builtins = [dict(c, builtin=True) for c in CASES if not str(c.get('id','')).startswith('custom_')]
    return {'cases':builtins + [dict(c, builtin=False) for c in custom]}

@app.post('/api/admin/case-builder/cases')
async def admin_case_builder_save(payload: dict, user=Depends(authorized_user)):
    require_admin(user)
    await ensure_case_builder_schema()
    case_id = str(payload.get('id') or '').strip()
    if not case_id:
        case_id = 'custom_' + secrets.token_hex(6)
    builtin_ids = {str(c.get('id')) for c in _CASES_BASELINE}
    if case_id not in builtin_ids and not re.fullmatch(r'custom_[a-f0-9]{6,24}',case_id):
        raise HTTPException(400,'Некорректный ID кейса')
    name = re.sub(r'\s+',' ',str(payload.get('name') or '').strip())[:64]
    if not name: raise HTTPException(400,'Укажи название кейса')
    try:
        price = int(payload.get('price_cents',0))
    except Exception: raise HTTPException(400,'Некорректная цена')
    if not 0 <= price <= 100000000: raise HTTPException(400,'Цена вне допустимого диапазона')
    incoming = payload.get('items')
    if not isinstance(incoming,list) or not incoming: raise HTTPException(400,'Добавь хотя бы один предмет')
    items=[]
    for row in incoming[:300]:
        if not isinstance(row,dict): continue
        item_name=str(row.get('name') or '').strip()[:180]
        kind=str(row.get('kind') or 'Other')[:32]
        value=int(row.get('value_cents') or 0)
        if not item_name or value < 0: continue
        # The catalog item ID/name is retained exactly; this is also the resolver key.
        items.append((item_name,kind,value,value))
    if not items: raise HTTPException(400,'Нет корректных предметов')
    cover = str(payload.get('case_image_url') or '').strip()[:1000]
    if cover and not (cover.startswith('https://') or cover.startswith('/static/')):
        raise HTTPException(400,'Обложка должна быть HTTPS-ссылкой или локальным файлом')
    previous = next((c for c in _CASES_BASELINE if c['id']==case_id), {})
    try: display_order = max(1, min(999, int(payload.get('display_order', previous.get('display_order', 999)))))
    except Exception: display_order = int(previous.get('display_order', 999) or 999)
    border_style = str(payload.get('border_style', previous.get('border_style', 'purple')))
    if border_style not in ('none','purple','red','green','orange','blue'): border_style = 'purple'
    case = {'id':case_id,'name':name.upper(),'emoji':str(payload.get('emoji') or previous.get('emoji') or '🎁'),
            'case_market_name':str(previous.get('case_market_name') or ''),
            'case_image_url':cover or previous.get('case_image_url',''),
            'price':price,'lo':min(x[2] for x in items),
            'hi':max(x[3] for x in items),'color':str(payload.get('color') or previous.get('color') or '#8065ff')[:16],
            'display_order':display_order, 'is_hit':bool(payload.get('is_hit', previous.get('is_hit', False))),
            'border_style':border_style,
            'items':items,'is_custom':case_id.startswith('custom_')}
    now=time.time()
    async with aiosqlite.connect(DB_PATH,timeout=30) as con:
        await con.execute('INSERT INTO custom_cases(id,payload,created_at,updated_at) VALUES(?,?,?,?) ON CONFLICT(id) DO UPDATE SET payload=excluded.payload,updated_at=excluded.updated_at',
                          (case_id,json.dumps(case,ensure_ascii=False),now,now))
        await con.commit()
    await load_custom_cases()
    return {'ok':True,'case':case}

@app.delete('/api/admin/case-builder/cases/{case_id}')
async def admin_case_builder_delete(case_id: str, user=Depends(authorized_user)):
    require_admin(user)
    if not case_id.startswith('custom_'): raise HTTPException(400,'Стандартные кейсы нельзя удалить')
    async with aiosqlite.connect(DB_PATH,timeout=30) as con:
        await con.execute('DELETE FROM custom_cases WHERE id=?',(case_id,))
        await con.commit()
    await load_custom_cases()
    return {'ok':True}

@app.post('/api/admin/case-builder/upload-cover')
async def admin_case_builder_upload_cover(payload: dict, user=Depends(authorized_user)):
    require_admin(user)
    data=str(payload.get('data') or '')
    if ',' in data: data=data.split(',',1)[1]
    try: raw=base64.b64decode(data,validate=True)
    except Exception: raise HTTPException(400,'Некорректное изображение')
    if len(raw)>5*1024*1024: raise HTTPException(413,'Максимальный размер обложки — 5 МБ')
    ext=str(payload.get('ext') or 'png').lower()
    if ext not in ('png','jpg','jpeg','webp'): raise HTTPException(400,'Формат: PNG, JPG или WEBP')
    folder=WEB_DIR/'assets'/'cases'/'custom'
    folder.mkdir(parents=True,exist_ok=True)
    filename='case-'+secrets.token_hex(8)+'.'+('jpg' if ext=='jpeg' else ext)
    (folder/filename).write_bytes(raw)
    return {'ok':True,'url':'/static/assets/cases/custom/'+filename}

@app.get('/api/admin/case-builder/image-check')
async def admin_case_builder_image_check(name: str, user=Depends(authorized_user)):
    require_admin(user)
    url=await get_catalog_image(name)
    return {'name':name,'image_url':url,'found':bool(url)}


@app.on_event('startup')
async def start_jakoni_feature_workers():
    global _feature_market_task
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        await ensure_feature_schema(con)
        await ensure_race_completion_schema(con)
        await con.commit()
        await con.execute('BEGIN IMMEDIATE')
        await apply_bot_market_price_increase_once(con)
        await _ensure_bot_market_cycle(con)
        await con.commit()
    if _feature_market_task is None or _feature_market_task.done():
        _feature_market_task = asyncio.create_task(bot_market_worker())


@app.get('/api/features/status')
async def feature_status(user=Depends(authorized_user)):
    uid = int(user['id']); now = time.time()
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        await ensure_feature_schema(con)
        settings = await feature_settings(con)
        cur = await con.execute('SELECT tier,expires_at FROM app_subscriptions WHERE user_id=?', (uid,))
        sub = await cur.fetchone()
        cur = await con.execute('SELECT expires_at FROM app_market_hunters WHERE user_id=?', (uid,))
        hunter = await cur.fetchone()
        cur = await con.execute('SELECT balance_cents FROM app_safe_balances WHERE user_id=?', (uid,))
        safe = await cur.fetchone()
        cur = await con.execute('SELECT claim_type,MAX(claimed_at) FROM app_feature_daily_claims WHERE user_id=? GROUP BY claim_type', (uid,))
        claim_rows = await cur.fetchall()
        claims = [str(r[0]) for r in claim_rows if float(r[1] or 0)>now-86400]
        daily_case_remaining = {str(r[0]): max(0,int(86400-(now-float(r[1] or 0)))) for r in claim_rows}
        cur = await con.execute('SELECT claimed_at FROM app_free_case_claims WHERE user_id=?', (uid,))
        free_claim = await cur.fetchone()
        cur = await con.execute('SELECT claimed_at FROM daily_case_claims WHERE user_id=?', (uid,))
        daily_claim = await cur.fetchone()
    tier = str(sub[0]) if sub and float(sub[1]) > now else ''
    return {'subscription': {'tier': tier, 'expires_at': float(sub[1]) if sub else 0},
        'market_hunter_expires_at': float(hunter[0]) if hunter else 0,
        'safe_balance_cents': int(safe[0]) if safe else 0,
        'daily_claims': claims, 'subscription_case_remaining_seconds': daily_case_remaining,
        'free_case_remaining_seconds': max(0, int(86400-(now-float(free_claim[0])))) if free_claim else 0,
        'daily_case_remaining_seconds': max(0, int(86400-(now-float(daily_claim[0])))) if daily_claim else 0,
        'settings_public': {'premium_stars': settings['premium_stars'], 'premium_plus_stars': settings['premium_plus_stars'],
            'market_hunter_stars': settings['market_hunter_stars'], 'free_reset_stars': settings['free_reset_stars'],
            'daily_reset_stars': settings['daily_reset_stars'],
            'safe_min_open_cents': settings['safe_min_open_cents']}}


@app.get('/api/bot-market')
async def get_bot_market(user=Depends(authorized_user)):
    uid = int(user['id']); now = time.time()
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        await ensure_feature_schema(con)
        await con.commit()
        await con.execute('BEGIN IMMEDIATE')
        cycle_id, starts, ends = await _ensure_bot_market_cycle(con)
        cur = await con.execute('SELECT tier,expires_at FROM app_subscriptions WHERE user_id=?', (uid,))
        sub = await cur.fetchone()
        premium_plus = bool(sub and sub[0] == 'premium_plus' and float(sub[1]) > now)
        cur = await con.execute('''SELECT id,slot,market_hash_name,display_name,image_url,base_value_cents,price_cents,stock,initial_stock,category,premium_only
            FROM app_bot_market_lots WHERE cycle_id=? ORDER BY slot''', (cycle_id,))
        rows = await cur.fetchall()
        await con.commit()
    return {'cycle_id': cycle_id, 'next_reset_at': ends, 'remaining_seconds': max(0, int(ends-now)),
        'premium_plus': premium_plus, 'lots': [{'id':r[0],'slot':r[1],'market_hash_name':r[2],'name':r[3],
            'image_url':('/api/skin-image?name=' + quote(str(r[2] or ''))) if r[2] else (r[4] or ''),
            'base_value_cents':r[5], 'price_cents':r[6], 'stock':r[7],
            'initial_stock':r[8], 'category':r[9], 'premium_only':bool(r[10]),
            'locked':bool(r[10]) and not premium_plus, 'sold_out':int(r[7])<=0} for r in rows]}


@app.post('/api/bot-market/{lot_id}/buy')
async def buy_bot_market_lot(lot_id: int, user=Depends(authorized_user)):
    uid = int(user['id']); now = time.time()
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        await ensure_feature_schema(con)
        await con.commit()
        await con.execute('BEGIN IMMEDIATE')
        cur = await con.execute('SELECT tier,expires_at FROM app_subscriptions WHERE user_id=?', (uid,))
        sub = await cur.fetchone()
        premium_plus = bool(sub and sub[0] == 'premium_plus' and float(sub[1]) > now)
        cur = await con.execute('''SELECT cycle_id,market_hash_name,display_name,image_url,price_cents,stock,premium_only
            FROM app_bot_market_lots WHERE id=?''', (lot_id,))
        lot = await cur.fetchone()
        if not lot:
            await con.rollback(); raise HTTPException(404, 'Лот не найден или уже обновлён')
        if float((await (await con.execute('SELECT ends_at FROM app_bot_market_state WHERE id=1')).fetchone())[0]) <= now:
            await con.rollback(); raise HTTPException(409, 'Маркет обновляется. Обнови страницу.')
        if lot[6] and not premium_plus:
            await con.rollback(); raise HTTPException(403, 'Первый слот доступен только подписчикам Премиум+')
        if int(lot[5]) <= 0:
            await con.rollback(); raise HTTPException(409, 'Раскуплено')
        cur = await con.execute('SELECT balance_cents FROM users WHERE user_id=? AND is_active=1', (uid,))
        balance = await cur.fetchone()
        price = int(lot[4])
        if not balance or int(balance[0]) < price:
            await con.rollback(); raise HTTPException(400, 'Недостаточно монет')
        cur = await con.execute('UPDATE app_bot_market_lots SET stock=stock-1 WHERE id=? AND stock>0', (lot_id,))
        if cur.rowcount != 1:
            await con.rollback(); raise HTTPException(409, 'Лот только что раскупили')
        cur = await con.execute('UPDATE users SET balance_cents=balance_cents-? WHERE user_id=? AND balance_cents>=?', (price, uid, price))
        if cur.rowcount != 1:
            await con.rollback(); raise HTTPException(400, 'Недостаточно монет')
        cur = await con.execute('INSERT INTO user_inventory(user_id,item_name,item_image,value_cents,status,source) VALUES(?,?,?,?,?,?)',
            (uid, lot[1], lot[3] or '', price, 'available', 'bot_market'))
        item_id = cur.lastrowid
        await con.execute('INSERT INTO ledger(user_id,amount_cents,reason) VALUES(?,?,?)', (uid, -price, 'Покупка в Маркете бота'))
        await con.execute('INSERT INTO economy_events(user_id,event_type,amount_cents,details_json,created_at) VALUES(?,?,?,?,?)',
            (uid, 'bot_market_purchase', -price, _feature_json({'lot_id':lot_id,'item':lot[2]}), now))
        await con.commit()
    return {'ok':True,'item_id':item_id,'balance_cents':int(balance[0])-price,'message':'Предмет добавлен в инвентарь'}


async def create_feature_invoice(uid, product_type, stars, metadata=None):
    if not BOT_TOKEN:
        raise HTTPException(503, 'Оплата Telegram Stars не настроена')
    stars = int(stars)
    if stars < 1 or stars > 10000:
        raise HTTPException(400, 'Некорректная стоимость в Stars')
    payload = 'jakoni-feature:' + secrets.token_urlsafe(24)
    now = time.time()
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        await ensure_feature_schema(con)
        if product_type == 'safe_open':
            cur = await con.execute('SELECT balance_cents FROM app_safe_balances WHERE user_id=?', (uid,))
            safe = await cur.fetchone(); amount = int(safe[0]) if safe else 0
            settings = await feature_settings(con)
            if amount < int(settings['safe_min_open_cents']):
                raise HTTPException(400, f"Для открытия сейфа нужно накопить минимум {int(settings['safe_min_open_cents'])/100:.2f} монет")
            await con.execute("UPDATE app_feature_payments SET status='expired' WHERE user_id=? AND product_type='safe_open' AND status='pending' AND created_at<?", (uid, time.time()-1800))
            cur = await con.execute("SELECT 1 FROM app_feature_payments WHERE user_id=? AND product_type='safe_open' AND status='pending'", (uid,))
            if await cur.fetchone():
                raise HTTPException(409, 'У тебя уже есть неоплаченный счёт на открытие сейфа')
            stars = max(1, int((amount / 120 * float(settings['safe_price_factor'])) + 0.999999))
            metadata = {'amount_cents': amount}
        await con.execute('INSERT INTO app_feature_payments(payload,user_id,product_type,stars,metadata_json,status,created_at) VALUES(?,?,?,?,? ,\'pending\',?)',
            (payload, uid, product_type, stars, _feature_json(metadata or {}), now))
        await con.commit()
    title_map = {'premium':'Премиум · 30 дней','premium_plus':'Премиум+ · 30 дней','market_hunter':'Охотник за маркетом · 7 дней',
    'free_reset':'Сброс бесплатного кейса','daily_reset':'Сброс ежедневного дропа','safe_open':'Открытие накопительного сейфа'}
    description = title_map.get(product_type, 'Покупка JAKONI UP')
    try:
        link = await telegram_bot_api('createInvoiceLink', {'title':title_map.get(product_type,'JAKONI UP')[:32],
            'description':description[:255], 'payload':payload, 'provider_token':'', 'currency':'XTR',
            'prices':[{'label':f'{stars} Telegram Stars','amount':stars}]})
    except Exception:
        async with aiosqlite.connect(DB_PATH, timeout=30) as con:
            await con.execute("UPDATE app_feature_payments SET status='invoice_error' WHERE payload=? AND status='pending'", (payload,)); await con.commit()
        raise
    return {'ok':True,'invoice_url':link,'stars':stars,'product_type':product_type}


@app.post('/api/features/invoice')
async def feature_invoice(payload: dict, user=Depends(authorized_user)):
    uid = int(user['id']); product = str(payload.get('product_type','')).strip()
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        await ensure_feature_schema(con); settings = await feature_settings(con)
    metadata = {}
    if product == 'premium': stars = int(settings['premium_stars'])
    elif product == 'premium_plus': stars = int(settings['premium_plus_stars'])
    elif product == 'market_hunter': stars = int(settings['market_hunter_stars'])
    elif product in ('free_reset','daily_reset'):
        stars = int(settings['free_reset_stars'] if product == 'free_reset' else settings['daily_reset_stars'])
        async with aiosqlite.connect(DB_PATH, timeout=30) as con:
            if product == 'free_reset':
                cur=await con.execute('SELECT claimed_at FROM app_free_case_claims WHERE user_id=?',(uid,)); claim=await cur.fetchone()
            else:
                cur=await con.execute('SELECT claimed_at FROM daily_case_claims WHERE user_id=?',(uid,)); claim=await cur.fetchone()
        if not claim or time.time()-float(claim[0])>=86400:
            raise HTTPException(409,'Таймер уже завершён — награда доступна бесплатно')
        async with aiosqlite.connect(DB_PATH, timeout=30) as con:
            await con.execute("UPDATE app_feature_payments SET status='expired' WHERE user_id=? AND product_type=? AND status='pending' AND created_at<?",(uid,product,time.time()-1800))
            cur=await con.execute("SELECT 1 FROM app_feature_payments WHERE user_id=? AND product_type=? AND status='pending'",(uid,product))
            if await cur.fetchone(): raise HTTPException(409,'У тебя уже есть неоплаченный счёт на сброс таймера')
            await con.commit()
    elif product == 'safe_open':
        stars = 1
    else:
        raise HTTPException(400, 'Неизвестный тип покупки')
    return await create_feature_invoice(uid, product, stars, metadata)


async def process_feature_star_payment(message):
    user_obj = message.get('from') or {}; payment = message.get('successful_payment') or {}
    try:
        uid=int(user_obj.get('id',0)); stars=int(payment.get('total_amount',0)); payload=str(payment.get('invoice_payload') or '')
        charge=str(payment.get('telegram_payment_charge_id') or ''); provider=str(payment.get('provider_payment_charge_id') or '')
    except Exception: return False
    if not payload.startswith('jakoni-feature:'):
        return False
    if not uid or not charge or payment.get('currency')!='XTR':
        return True
    now=time.time(); result={}; notify_text=''
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        await ensure_feature_schema(con); await con.commit(); await con.execute('BEGIN IMMEDIATE')
        cur=await con.execute('SELECT product_type,stars,metadata_json,status FROM app_feature_payments WHERE payload=? AND user_id=?',(payload,uid))
        row=await cur.fetchone()
        if not row or int(row[1])!=stars or row[3]!='pending':
            await con.rollback(); print('[JAKONI] rejected feature Stars payment: payload/amount/status mismatch'); return True
        cur=await con.execute('SELECT 1 FROM app_feature_payments WHERE telegram_charge_id=?',(charge,))
        if await cur.fetchone(): await con.rollback(); return True
        product=str(row[0]); metadata=json.loads(row[2] or '{}')
        if product in ('premium','premium_plus'):
            tier=product; days=30
            cur=await con.execute('SELECT tier,expires_at FROM app_subscriptions WHERE user_id=?',(uid,)); old=await cur.fetchone()
            expiry=max(now,float(old[1]) if old else 0)+days*86400
            if old and old[0]=='premium_plus' and float(old[1])>now: tier='premium_plus'
            await con.execute('INSERT INTO app_subscriptions(user_id,tier,expires_at,updated_at) VALUES(?,?,?,?) ON CONFLICT(user_id) DO UPDATE SET tier=excluded.tier,expires_at=excluded.expires_at,updated_at=excluded.updated_at',(uid,tier,expiry,now))
            bonus=int(FEATURE_DEFAULTS['premium_bonus_cents'] if product=='premium' else FEATURE_DEFAULTS['premium_plus_bonus_cents'])
            settings=await feature_settings(con); bonus=int(settings['premium_bonus_cents'] if product=='premium' else settings['premium_plus_bonus_cents'])
            await con.execute('UPDATE users SET balance_cents=balance_cents+?,total_earned_cents=total_earned_cents+? WHERE user_id=? AND is_active=1',(bonus,bonus,uid))
            await con.execute('INSERT INTO ledger(user_id,amount_cents,reason) VALUES(?,?,?)',(uid,bonus,'Бонус за подписку '+('Премиум+' if tier=='premium_plus' else 'Премиум')))
            result={'tier':tier,'expires_at':expiry,'bonus_cents':bonus}; notify_text=f'Подписка {"Премиум+" if tier=="premium_plus" else "Премиум"} активирована на 30 дней. Бонус: {bonus/100:.2f} монет.'
        elif product=='market_hunter':
            cur=await con.execute('SELECT expires_at FROM app_market_hunters WHERE user_id=?',(uid,)); old=await cur.fetchone()
            expiry=max(now,float(old[0]) if old else 0)+7*86400
            await con.execute('INSERT INTO app_market_hunters(user_id,expires_at,updated_at) VALUES(?,?,?) ON CONFLICT(user_id) DO UPDATE SET expires_at=excluded.expires_at,updated_at=excluded.updated_at',(uid,expiry,now))
            result={'expires_at':expiry}; notify_text='Бустер «Охотник за маркетом» активирован на 7 дней.'
        elif product=='daily_reset':
            await con.execute('DELETE FROM daily_case_claims WHERE user_id=?',(uid,)); result={'reset':'daily_case'}; notify_text='Таймер ежедневного дропа сброшен. Забирай награду!'
        elif product=='free_reset':
            await con.execute('DELETE FROM app_free_case_claims WHERE user_id=?',(uid,)); result={'reset':'free_case'}; notify_text='Таймер бесплатного кейса сброшен. Забирай награду!'
        elif product=='safe_open':
            amount=int(metadata.get('amount_cents',0)); cur=await con.execute('SELECT balance_cents FROM app_safe_balances WHERE user_id=?',(uid,)); safe=await cur.fetchone()
            if not safe or int(safe[0])<amount or amount<=0:
                await con.rollback(); print('[JAKONI] safe payment requires review: balance changed',uid); return True
            await con.execute('UPDATE app_safe_balances SET balance_cents=balance_cents-?,updated_at=? WHERE user_id=? AND balance_cents>=?',(amount,now,uid,amount))
            await con.execute('UPDATE users SET balance_cents=balance_cents+?,total_earned_cents=total_earned_cents+? WHERE user_id=?',(amount,amount,uid))
            await con.execute('INSERT INTO ledger(user_id,amount_cents,reason) VALUES(?,?,?)',(uid,amount,'Открытие накопительного сейфа'))
            result={'released_cents':amount}; notify_text=f'Сейф открыт! На баланс переведено {amount/100:.2f} монет.'
        else:
            await con.rollback(); return True
        await con.execute("UPDATE app_feature_payments SET status='paid',telegram_charge_id=?,provider_charge_id=?,paid_at=?,result_json=? WHERE payload=? AND status='pending'",(charge,provider,now,_feature_json(result),payload))
        await con.execute('INSERT INTO economy_events(user_id,event_type,amount_cents,details_json,created_at) VALUES(?,?,?,?,?)',(uid,'feature_'+product,0,_feature_json({'stars':stars,'result':result,'charge_id':charge}),now))
        await con.commit()
    try: await telegram_bot_api('sendMessage',{'chat_id':uid,'text':'✅ Оплата подтверждена. '+notify_text})
    except Exception as exc: print('[JAKONI] feature payment notification failed:',type(exc).__name__)
    return True


# Extend the existing payment handlers without changing ordinary balance top-ups.
_original_process_star_successful_payment = process_star_successful_payment
async def process_star_successful_payment(message):
    handled = await process_feature_star_payment(message)
    if handled:
        return
    await _original_process_star_successful_payment(message)

_original_process_star_pre_checkout = process_star_pre_checkout
async def process_star_pre_checkout(query):
    payload=str(query.get('invoice_payload') or '')
    if payload.startswith('jakoni-feature:'):
        sender=query.get('from') or {}
        try: uid=int(sender.get('id',0)); stars=int(query.get('total_amount',0))
        except Exception: uid=0; stars=0
        async with aiosqlite.connect(DB_PATH, timeout=30) as con:
            cur=await con.execute("SELECT 1 FROM app_feature_payments WHERE payload=? AND user_id=? AND stars=? AND status='pending'",(payload,uid,stars))
            valid=bool(await cur.fetchone()) and query.get('currency')=='XTR'
        answer={'pre_checkout_query_id':str(query.get('id') or ''),'ok':bool(valid)}
        if not valid: answer['error_message']='Счёт недействителен. Создай новый запрос на оплату.'
        await telegram_bot_api('answerPreCheckoutQuery',answer)
        return
    await _original_process_star_pre_checkout(query)


async def _premium_daily_case_pool(kind: str):
    """Build a non-empty daily skin pool from the live LIS-SKINS catalogue.

    The catalogue is a RUB snapshot (100 cents = 1 Moon). Exact-price-only
    queries were brittle: a perfectly valid catalogue can have no item priced
    at exactly 10.00 or 20.00. Prefer the target price, then use the available
    10–24.99 Moon skin range without inventing items or changing their value.
    """
    if kind not in ('premium', 'premium_plus'):
        raise HTTPException(400, 'Неизвестный ежедневный дроп')
    target = 1000 if kind == 'premium' else 2000

    preferred_low, preferred_high = ((1000, 1499) if kind == 'premium' else (1500, 2499))

    async def fetch_pool(low, high):
        async with aiosqlite.connect(DB_PATH, timeout=30) as con:
            cur = await con.execute("""
                SELECT market_hash_name, display_name, image_url, price_cents
                FROM upgrade_catalog
                WHERE price_cents BETWEEN ? AND ?
                  AND market_hash_name LIKE '% | %'
                  AND market_hash_name NOT LIKE 'DOTA2::%'
                  AND market_hash_name NOT LIKE 'Sticker |%'
                  AND market_hash_name NOT LIKE 'Graffiti |%'
                  AND market_hash_name NOT LIKE 'Patch |%'
                  AND TRIM(COALESCE(display_name,''))<>''
                ORDER BY ABS(price_cents - ?), market_hash_name COLLATE NOCASE
                LIMIT 12
            """, (low, high, target))
            return await cur.fetchall()

    rows = await fetch_pool(preferred_low, preferred_high)
    # If the preferred tier is temporarily sparse, fall back to the full
    # supported daily-drop range, still ranking the closest values first.
    if not rows:
        rows = await fetch_pool(1000, 2499)
    # On a cold deployment, let the same catalogue importer used by upgrades
    # populate the table once before reporting that no rewards are available.
    if not rows:
        try:
            await populate_upgrade_catalog()
        except Exception as exc:
            print(f'[JAKONI_PREMIUM_POOL_POPULATE] {type(exc).__name__}: {exc}')
        rows = await fetch_pool(preferred_low, preferred_high)
        if not rows:
            rows = await fetch_pool(1000, 2499)
    if not rows:
        raise HTTPException(503, 'Каталог скинов временно загружается. Попробуй ещё раз чуть позже.')

    result = []
    for market_name, display_name, image_url, price in rows:
        market_name = str(market_name or '').strip()
        if not market_name:
            continue
        image = '/api/skin-image?name=' + quote(market_name, safe='')
        clean_display = re.sub(
            r'\s+\((?:Factory New|Minimal Wear|Field-Tested|Well-Worn|Battle-Scarred)\)$',
            '', str(display_name or market_name), flags=re.IGNORECASE
        )
        result.append((market_name, clean_display, image, int(price)))
    if not result:
        raise HTTPException(503, 'В каталоге пока нет подходящих скинов для ежедневного дропа')
    return result


@app.get('/api/features/daily-case/catalog')
async def premium_daily_case_catalog(kind: str='premium', user=Depends(authorized_user)):
    uid=int(user['id']); now=time.time()
    if kind not in ('premium','premium_plus'): raise HTTPException(400,'Неизвестный ежедневный дроп')
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        await ensure_feature_schema(con)
        cur=await con.execute('SELECT tier,expires_at FROM app_subscriptions WHERE user_id=?',(uid,)); sub=await cur.fetchone()
        if not sub or float(sub[1])<=now or (kind=='premium_plus' and sub[0]!='premium_plus'):
            raise HTTPException(403,'Для этого дропа нужна активная подписка')
        cur=await con.execute('SELECT claimed_at FROM app_feature_daily_claims WHERE user_id=? AND claim_type=? ORDER BY claimed_at DESC LIMIT 1',(uid,kind)); old=await cur.fetchone()
        remaining=max(0,int(86400-(now-float(old[0])))) if old else 0
    rows = await _premium_daily_case_pool(kind)
    return {
        'kind': kind,
        'remaining_seconds': remaining,
        'items': [
            {'name': re.sub(r'\s+\((?:Factory New|Minimal Wear|Field-Tested|Well-Worn|Battle-Scarred)\)$', '', display_name, flags=re.IGNORECASE),
             'market_hash_name': market_name, 'image_url': image, 'value_cents': price}
            for market_name, display_name, image, price in rows
        ]
    }


@app.post('/api/features/daily-case/claim')
async def claim_premium_daily_case(payload: dict = None, user=Depends(authorized_user)):
    uid=int(user['id']); kind=str((payload or {}).get('kind','premium'))
    if kind not in ('premium','premium_plus'): raise HTTPException(400,'Неизвестный ежедневный дроп')
    # Draw only from the real catalogue items shown in the daily-drop pool.
    pool = await _premium_daily_case_pool(kind)
    item = random.choice(pool)
    now=time.time()
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        await ensure_feature_schema(con); await con.commit(); await con.execute('BEGIN IMMEDIATE')
        cur=await con.execute('SELECT tier,expires_at FROM app_subscriptions WHERE user_id=?',(uid,)); sub=await cur.fetchone()
        if not sub or float(sub[1])<=now or (kind=='premium_plus' and sub[0]!='premium_plus'):
            await con.rollback(); raise HTTPException(403,'Для этого дропа нужна активная подписка')
        cur=await con.execute('SELECT claimed_at FROM app_feature_daily_claims WHERE user_id=? AND claim_type=? ORDER BY claimed_at DESC LIMIT 1',(uid,kind))
        previous=await cur.fetchone()
        if previous and now-float(previous[0])<86400:
            remaining=max(1,int(86400-(now-float(previous[0]))))
            await con.rollback()
            raise HTTPException(409, 'Следующий дроп будет доступен через '+str(remaining)+' секунд')
        market_name, display_name, image, value = item
        cur=await con.execute('INSERT INTO user_inventory(user_id,item_name,item_image,value_cents,status,source) VALUES(?,?,?,?,?,?)',(uid,market_name,image,value,'available','daily_'+kind+'_subscription'))
        item_id=cur.lastrowid
        await con.execute('INSERT INTO app_feature_daily_claims(user_id,claim_type,claim_date,claimed_at,item_id) VALUES(?,?,?,?,?)',(uid,kind,str(int(now)),now,item_id))
        await con.commit()
    return {'ok':True,'kind':kind,'remaining_seconds':86400,'item':{
        'id':item_id,'name':display_name,'market_hash_name':market_name,
        'image_url':image,'value_cents':value
    }}


@app.post('/api/features/free-case/claim')
async def claim_extra_free_case(user=Depends(authorized_user)):
    uid=int(user['id']); now=time.time()
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        await ensure_feature_schema(con); await con.commit(); await con.execute('BEGIN IMMEDIATE')
        cur=await con.execute('SELECT claimed_at FROM app_free_case_claims WHERE user_id=?',(uid,)); old=await cur.fetchone()
        if old and now-float(old[0])<86400:
            await con.rollback(); raise HTTPException(429,'Бесплатный кейс ещё на перезарядке')
        # Use the same 10–18 crystal pool as the visible daily free case.
        # The pool contains ten distinct CS2 skins; one is awarded per claim.
        await ensure_free_case_catalog()
        free_pool = DAILY_FREE_CASE.get('items') or []
        if not free_pool:
            await con.rollback()
            raise HTTPException(503, 'Каталог бесплатного кейса временно недоступен')
        chosen = random.choice(free_pool)
        market_name = str(chosen[0])
        cur = await con.execute('''
            SELECT market_hash_name, display_name, image_url, price_cents
            FROM upgrade_catalog WHERE market_hash_name=? AND price_cents BETWEEN 1000 AND 1800
            LIMIT 1
        ''', (market_name,))
        item = await cur.fetchone()
        if not item:
            await con.rollback()
            raise HTTPException(503, 'Предмет бесплатного кейса больше недоступен в каталоге')
        cur=await con.execute('INSERT INTO user_inventory(user_id,item_name,item_image,value_cents,status,source) VALUES(?,?,?,?,?,?)',(uid,str(item[0]),str(item[2] or ''),int(item[3]),'available','free_case'))
        item_id=cur.lastrowid
        await con.execute('INSERT INTO app_free_case_claims(user_id,claimed_at) VALUES(?,?) ON CONFLICT(user_id) DO UPDATE SET claimed_at=excluded.claimed_at',(uid,now))
        await con.commit()
    return {'ok':True,'item':{'id':item_id,'name':str(item[1] or item[0]),'image_url':str(item[2] or ''),'value_cents':int(item[3])}}


@app.get('/api/features/safe')
async def feature_safe(user=Depends(authorized_user)):
    uid=int(user['id'])
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        await ensure_feature_schema(con); settings=await feature_settings(con)
        cur=await con.execute('SELECT balance_cents FROM app_safe_balances WHERE user_id=?',(uid,)); row=await cur.fetchone()
    amount=int(row[0]) if row else 0
    stars=max(1,int(amount/120*float(settings['safe_price_factor'])+0.999999)) if amount else 0
    return {'balance_cents':amount,'minimum_cents':int(settings['safe_min_open_cents']),'can_open':amount>=int(settings['safe_min_open_cents']),
        'open_stars':stars,'cashback_percent':int(settings['safe_cashback_percent'])}


@app.get('/api/admin/features/settings')
async def admin_feature_settings(user=Depends(authorized_user)):
    require_admin(user)
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        await ensure_feature_schema(con); return {'settings':await feature_settings(con)}


@app.put('/api/admin/features/settings')
async def update_admin_feature_settings(payload: dict, user=Depends(authorized_user)):
    require_admin(user); incoming=payload.get('settings') if isinstance(payload.get('settings'),dict) else payload
    allowed=set(FEATURE_DEFAULTS)
    clean={}
    for key,value in incoming.items():
        if key not in allowed: continue
        elif key == 'market_item_names':
            if not isinstance(value,list): raise HTTPException(400,f'{key} должен быть списком')
            clean[key]=[str(x).strip()[:160] for x in value if str(x).strip()][:1000]
        elif key=='safe_cashback_mode':
            if value not in ('loss','opening'): raise HTTPException(400,'Недопустимый режим сейфа')
            clean[key]=value
        elif key in ('safe_price_factor',):
            try:
                clean[key]=float(value)
            except (TypeError,ValueError,OverflowError):
                raise HTTPException(400,f'Некорректное значение {key}')
            if key=='safe_price_factor': clean[key]=max(0.1,min(0.9,clean[key]))
            else: clean[key]=max(0.1,min(1.0,clean[key]))
        else:
            try:
                clean[key]=int(value)
            except (TypeError,ValueError,OverflowError):
                raise HTTPException(400,f'Некорректное значение {key}')
    for key in ('market_markup_min_pct','market_markup_max_pct','safe_cashback_percent'):
        if key in clean and not 0<=clean[key]<=100: raise HTTPException(400,f'Некорректное значение {key}')
    for key in ('premium_stars','premium_plus_stars','market_hunter_stars','free_reset_stars','daily_reset_stars'):
        if key in clean and not 1<=clean[key]<=10000: raise HTTPException(400,f'Некорректная цена {key}')
    if 'safe_min_open_cents' in clean and clean['safe_min_open_cents']<1: raise HTTPException(400,'Минимальный порог сейфа должен быть больше нуля')
    if 'market_slots' in clean and not 4<=clean['market_slots']<=16: raise HTTPException(400,'Количество слотов маркета должно быть от 4 до 16')
    for key in ('market_slots','market_cheap_stock_min','market_cheap_stock_max','market_mid_stock_min','market_mid_stock_max','market_expensive_stock_min','market_expensive_stock_max','market_premium_slot_stock_min','market_premium_slot_stock_max'):
        if key in clean and not 1<=clean[key]<=100: raise HTTPException(400,f'Некорректное значение {key}')
    for low_key,high_key in (('market_cheap_stock_min','market_cheap_stock_max'),('market_mid_stock_min','market_mid_stock_max'),('market_expensive_stock_min','market_expensive_stock_max'),('market_premium_slot_stock_min','market_premium_slot_stock_max')):
        if low_key in clean or high_key in clean:
            current=await feature_settings()
            if int(clean.get(low_key,current[low_key]))>int(clean.get(high_key,current[high_key])): raise HTTPException(400,f'{low_key} не может быть больше {high_key}')
    for key in ('market_cheap_weight','market_mid_weight','market_expensive_weight'):
        if key in clean and not 0<=clean[key]<=10000: raise HTTPException(400,f'Некорректный вес {key}')
    if any(k in clean for k in ('market_cheap_weight','market_mid_weight','market_expensive_weight')):
        current=await feature_settings()
        if sum(int(clean.get(k,current[k])) for k in ('market_cheap_weight','market_mid_weight','market_expensive_weight'))<=0:
            raise HTTPException(400,'Сумма весов категорий маркета должна быть больше нуля')
    for key in ('premium_bonus_cents','premium_plus_bonus_cents'):
        if key in clean and not 0<=clean[key]<=100000000: raise HTTPException(400,f'Некорректное значение {key}')
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        await ensure_feature_schema(con)
        for key,value in clean.items():
            await con.execute('INSERT INTO app_feature_settings(setting_key,setting_value,updated_at,updated_by) VALUES(?,?,?,?) ON CONFLICT(setting_key) DO UPDATE SET setting_value=excluded.setting_value,updated_at=excluded.updated_at,updated_by=excluded.updated_by',(key,_feature_json(value),time.time(),int(user['id'])))
        await con.commit(); settings=await feature_settings(con)
    return {'ok':True,'settings':settings}


@app.post('/api/admin/bot-market/restart')
async def admin_restart_bot_market(user=Depends(authorized_user)):
    require_admin(user)
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        await ensure_feature_schema(con); await con.commit(); await con.execute('BEGIN IMMEDIATE')
        cycle,starts,ends=await _ensure_bot_market_cycle(con,force=True)
        await con.commit()
    return {'ok':True,'cycle_id':cycle,'next_reset_at':ends}


@app.post('/api/admin/subscriptions/grant')
async def admin_grant_subscription(payload: dict, user=Depends(authorized_user)):
    require_admin(user)
    try:
        target_id = int(payload.get('user_id') or 0)
        tier = str(payload.get('tier') or '').strip()
        days = max(1, min(3650, int(payload.get('days') or 30)))
    except Exception:
        raise HTTPException(400, 'Проверь Telegram ID, тип подписки и срок')
    if target_id <= 0 or tier not in ('premium', 'premium_plus', 'none'):
        raise HTTPException(400, 'Некорректные параметры выдачи подписки')
    now = time.time()
    async with aiosqlite.connect(DB_PATH, timeout=30) as con:
        await ensure_feature_schema(con)
        if tier == 'none':
            await con.execute('DELETE FROM app_subscriptions WHERE user_id=?', (target_id,))
            await con.commit()
            return {'ok': True, 'user_id': target_id, 'tier': '', 'expires_at': 0}
        cur = await con.execute('SELECT expires_at FROM app_subscriptions WHERE user_id=?', (target_id,))
        old = await cur.fetchone()
        expires = max(now, float(old[0]) if old else 0) + days * 86400
        await con.execute("INSERT INTO app_subscriptions(user_id,tier,expires_at,updated_at) VALUES(?,?,?,?) ON CONFLICT(user_id) DO UPDATE SET tier=excluded.tier,expires_at=excluded.expires_at,updated_at=excluded.updated_at", (target_id, tier, expires, now))
        await con.commit()
    return {'ok': True, 'user_id': target_id, 'tier': tier, 'expires_at': expires}
