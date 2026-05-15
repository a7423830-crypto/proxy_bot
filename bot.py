import asyncio
import logging
import re
import os
import time
from datetime import datetime
from collections import defaultdict

from dotenv import load_dotenv

import aiosqlite
import aiohttp
from aiohttp_socks import ProxyConnector

from aiogram import Bot, Dispatcher, Router, F
from aiogram.types import Message, InlineKeyboardMarkup, InlineKeyboardButton, CallbackQuery
from aiogram.filters import Command

load_dotenv()
TOKEN = os.getenv("BOT_TOKEN")

# ================== НАСТРОЙКИ ==================
CHECK_TIMEOUT = 8
UPDATE_INTERVAL = 1800      # 30 минут
CACHE_LIMIT = 150
MAX_REQUESTS_PER_MIN = 8

router = Router()
bot = Bot(token=TOKEN, parse_mode="HTML")

# ================== RATE LIMIT ==================
users_rate = defaultdict(list)

def check_rate_limit(user_id: int) -> bool:
    now = time.time()
    users_rate[user_id] = [t for t in users_rate[user_id] if now - t < 60]
    if len(users_rate[user_id]) >= MAX_REQUESTS_PER_MIN:
        return False
    users_rate[user_id].append(now)
    return True

# ================== БАЗА ДАННЫХ ==================
DB_NAME = "proxies.db"

async def init_db():
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute("""
            CREATE TABLE IF NOT EXISTS proxies (
                ip TEXT, port INTEGER, proxy_type TEXT,
                country TEXT, ping INTEGER, anonymity TEXT,
                last_checked TEXT,
                PRIMARY KEY (ip, port)
            )
        """)
        await db.commit()

async def save_proxy(p: dict):
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute("""
            INSERT OR REPLACE INTO proxies 
            VALUES (?, ?, ?, ?, ?, ?, ?)
        """, (
            p['ip'], p['port'], p['type'],
            p.get('country', '??'), p.get('ping', 999),
            p.get('anonymity', 'Unknown'), datetime.utcnow().isoformat()
        ))
        await db.commit()

async def get_proxies(limit=12, proxy_type=None, sort_by="ping"):
    async with aiosqlite.connect(DB_NAME) as db:
        query = "SELECT ip, port, proxy_type, country, ping, anonymity FROM proxies"
        params = []
        if proxy_type:
            query += " WHERE proxy_type = ?"
            params.append(proxy_type.lower())
        query += f" ORDER BY {sort_by} ASC LIMIT ?"
        params.append(limit)
        
        async with db.execute(query, params) as cursor:
            rows = await cursor.fetchall()
            return [
                f"{row[0]}:{row[1]} | {row[2].upper()} | {row[3]} | {row[4]}ms | {row[5]}"
                for row in rows
            ]

# ================== ИСТОЧНИКИ ПРОКСИ ==================
SOURCES = [
    "https://api.proxyscrape.com/v4/free-proxy-list/get?request=display_proxies&proxy_format=protocolipport&format=text",
    "https://raw.githubusercontent.com/proxifly/free-proxy-list/main/proxies/all/data.txt",
    "https://raw.githubusercontent.com/TheSpeedX/PROXY-List/master/http.txt",
    "https://raw.githubusercontent.com/TheSpeedX/PROXY-List/master/socks4.txt",
    "https://raw.githubusercontent.com/TheSpeedX/PROXY-List/master/socks5.txt",
    "https://raw.githubusercontent.com/monosans/proxy-list/main/proxies/all.txt",
]

# ================== ПОЛУЧЕНИЕ И ПРОВЕРКА ==================
async def fetch_raw_proxies():
    proxies = set()
    async with aiohttp.ClientSession() as session:
        for url in SOURCES:
            try:
                async with session.get(url, timeout=12) as resp:
                    if resp.status == 200:
                        text = await resp.text()
                        for line in text.splitlines():
                            line = line.strip()
                            if re.match(r'^\d{1,3}(\.\d{1,3}){3}:\d+$', line) or '://' in line:
                                proxies.add(line)
            except:
                continue
    return list(proxies)

async def get_country(ip: str):
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(f"http://ip-api.com/json/{ip}?fields=countryCode", timeout=5) as resp:
                if resp.status == 200:
                    data = await resp.json()
                    return data.get("countryCode", "??")
    except:
        return "??"

async def check_proxy(proxy_str: str):
    try:
        proxy_url = proxy_str if '://' in proxy_str else f"http://{proxy_str}"
        connector = ProxyConnector.from_url(proxy_url)

        start = asyncio.get_event_loop().time()

        async with aiohttp.ClientSession(
            connector=connector,
            timeout=aiohttp.ClientTimeout(total=CHECK_TIMEOUT)
        ) as session:
            async with session.get("https://httpbin.org/ip") as resp:
                if resp.status == 200:
                    ping = int((asyncio.get_event_loop().time() - start) * 1000)
                    data = await resp.json()
                    real_ip = data.get('origin', '').split(',')[0].strip()

                    ip_part = proxy_str.split('://')[-1].split(':')[0]
                    anonymity = "Elite" if real_ip != ip_part else "Anonymous"

                    ptype = "socks5" if "socks5" in proxy_url.lower() else \
                            "socks4" if "socks4" in proxy_url.lower() else "http"

                    country = await get_country(ip_part)

                    return {
                        "ip": ip_part,
                        "port": int(proxy_str.split(':')[-1]),
                        "type": ptype,
                        "ping": ping,
                        "anonymity": anonymity,
                        "country": country
                    }
    except:
        return None

# ================== ХЕНДЛЕРЫ ==================
@router.message(Command("start"))
async def start_cmd(message: Message):
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔥 Получить прокси", callback_data="new_proxy")]
    ])
    await message.answer(
        "<b>🌐 Прокси Бот</b>\n\n"
        "Выдаёт только рабочие бесплатные прокси.\n"
        "База обновляется автоматически каждые 30 минут.\n\n"
        "Команды:\n"
        "/proxy — случайный\n"
        "/http — HTTP/HTTPS\n"
        "/socks5 — SOCKS5\n"
        "/fast — самые быстрые\n"
        "/update — обновить сейчас\n"
        "/check ip:port — проверить вручную",
        reply_markup=kb
    )

@router.callback_query(F.data == "new_proxy")
async def new_proxy_callback(cb: CallbackQuery):
    if not check_rate_limit(cb.from_user.id):
        await cb.answer("⏳ Подожди немного", show_alert=True)
        return
    proxies = await get_proxies(limit=6)
    text = "\n\n".join(proxies) if proxies else "База пока пустая, жми /update"
    await cb.message.answer(text)
    await cb.answer()

@router.message(Command("proxy"))
async def random_proxy(message: Message):
    if not check_rate_limit(message.from_user.id):
        await message.answer("⏳ Слишком часто. Подожди 30–60 сек.")
        return
    proxies = await get_proxies(limit=8)
    await message.answer("\n\n".join(proxies) if proxies else "База пустая. Используй /update")

@router.message(Command("http"))
async def http_cmd(message: Message):
    proxies = await get_proxies(limit=10, proxy_type="http")
    await message.answer("📌 HTTP/HTTPS:\n\n" + "\n\n".join(proxies) if proxies else "Пока нет HTTP")

@router.message(Command("socks5"))
async def socks5_cmd(message: Message):
    proxies = await get_proxies(limit=10, proxy_type="socks5")
    await message.answer("📌 SOCKS5:\n\n" + "\n\n".join(proxies) if proxies else "Пока нет SOCKS5")

@router.message(Command("fast"))
async def fast_cmd(message: Message):
    proxies = await get_proxies(limit=10, sort_by="ping")
    await message.answer("⚡ Самые быстрые:\n\n" + "\n\n".join(proxies) if proxies else "Обнови базу")

@router.message(Command("update"))
async def update_cmd(message: Message):
    if not check_rate_limit(message.from_user.id):
        await message.answer("⏳ Подожди немного перед обновлением.")
        return
    await message.answer("🔄 Обновляю базу... (30–70 сек)")
    raw = await fetch_raw_proxies()
    tasks = [check_proxy(p) for p in raw[:400]]
    results = await asyncio.gather(*tasks)
    good = [r for r in results if r]
    for p in good[:CACHE_LIMIT]:
        await save_proxy(p)
    await message.answer(f"✅ Готово! Найдено <b>{len(good)}</b> рабочих прокси.")

@router.message(Command("check"))
async def check_cmd(message: Message):
    try:
        arg = message.text.split(maxsplit=1)[1].strip()
        await message.answer("🔍 Проверяю...")
        result = await check_proxy(arg)
        if result:
            text = f"{result['ip']}:{result['port']} | {result['type'].upper()} | {result['country']} | {result['ping']}ms | {result['anonymity']}"
            await message.answer(f"✅ Рабочий:\n{text}")
        else:
            await message.answer("❌ Прокси не работает или недоступен")
    except:
        await message.answer("Использование: `/check 1.2.3.4:8080`")

# ================== ФОНОВОЕ ОБНОВЛЕНИЕ ==================
async def background_update():
    while True:
        await asyncio.sleep(UPDATE_INTERVAL)
        try:
            raw = await fetch_raw_proxies()
            results = await asyncio.gather(*[check_proxy(p) for p in raw[:350]])
            good = [r for r in results if r]
            for p in good[:CACHE_LIMIT]:
                await save_proxy(p)
            logging.info(f"Background update: {len(good)} good proxies")
        except Exception as e:
            logging.error(f"Background error: {e}")

# ================== ЗАПУСК ==================
async def main():
    await init_db()
    logging.basicConfig(level=logging.INFO)
    
    dp = Dispatcher()
    dp.include_router(router)
    
    asyncio.create_task(background_update())
    
    print("🚀 Прокси-бот успешно запущен!")
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())