import asyncio
import hashlib
import hmac
import html
import json
import logging
import os
import re
import secrets
from typing import Optional
from urllib.parse import parse_qsl

import aiosqlite
from aiogram import Bot, Dispatcher, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import (
    BotCommand,
    BotCommandScopeChat,
    BotCommandScopeDefault,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    User,
    WebAppInfo,
)
from fastapi import FastAPI, Header, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel
import uvicorn

# ================= КОНФИГУРАЦИЯ =================
BOT_TOKEN = os.getenv("BOT_TOKEN", "9180669402:AAHJP0S-KrOzR9vvJbJ64YPUVabwkzXAR4E").strip()
BOT_USERNAME = os.getenv("BOT_USERNAME", "").strip().lstrip("@")


def detect_webapp_url() -> str:
    for env_key in ("WEBAPP_URL", "APP_URL", "PUBLIC_URL", "RENDER_EXTERNAL_URL"):
        val = os.getenv(env_key, "").strip().rstrip("/")
        if val.startswith("https://") and "example.com" not in val:
            return val
    railway_domain = os.getenv("RAILWAY_PUBLIC_DOMAIN", "").strip().lstrip("/")
    if railway_domain:
        return f"https://{railway_domain}"
    fly_app = os.getenv("FLY_APP_NAME", "").strip()
    if fly_app:
        return f"https://{fly_app}.fly.dev"
    return ""


WEBAPP_URL = detect_webapp_url()
PORT = int(os.getenv("PORT", "8000"))

SUPPORT_USERNAME = os.getenv("SUPPORT_USERNAME", "@otc_banker").strip()
SUPPORT_URL = os.getenv("SUPPORT_URL", "").strip()
GIF_ID = os.getenv(
    "GIF_ID",
    "CgACAgIAAxkBAAOIaypRaAbqr63tUKRwTC9h2XpZBWUAAmasAAJzoEhJ_P7y1AABFThsPQQ",
).strip()
LOG_CHANNEL_ID = int(os.getenv("LOG_CHANNEL_ID", "-1005810955735"))
GIFT_TARGET_URL = "tg://send_gift?to=otc_banker"
DB_PATH = os.getenv("DB_PATH", "otc_bot.db")

SUPPORTED_LANGS = ("ru", "en", "zh", "ar")
FIAT_CURRENCIES = ("RUB", "KZT", "UAH", "BYN", "AZN", "AMD", "EUR", "UZS")
FEE_RATE = 0.05

USER_COMMANDS = [BotCommand(command="start", description="Open menu")]
ADMIN_COMMANDS = [
    BotCommand(command="start", description="Open menu"),
    BotCommand(command="buy", description="Оплата сделки (для администраторов)"),
    BotCommand(command="dep", description="Выдать баланс пользователю (для администраторов)"),
    BotCommand(command="set_sdel", description="Установка количества сделок (для администраторов)"),
    BotCommand(command="set_ret", description="Установка рейтинга (для администраторов)"),
    BotCommand(command="links", description="Ссылки бота (для администраторов)"),
]

logging.basicConfig(level=logging.INFO)


def esc(val: Optional[str]) -> str:
    return html.escape(val or "")


def get_support_url() -> str:
    if SUPPORT_URL:
        return SUPPORT_URL
    return f"https://t.me/{SUPPORT_USERNAME.lstrip('@')}"


def parse_amount(raw: str) -> float:
    cleaned = raw.replace(",", ".").strip()
    match = re.search(r"\d+(?:\.\d+)?", cleaned)
    return float(match.group(0)) if match else 0.0


def resolve_balance_column(currency: str) -> Optional[str]:
    curr = currency.strip().upper()
    if curr in ("STARS", "STAR", "ЗВЕЗДЫ", "ЗВЁЗДЫ"):
        return "balance_stars"
    if curr in ("GRAM", "ГРАМ"):
        return "balance_gram"
    if curr == "FIAT" or curr in FIAT_CURRENCIES:
        return "balance_fiat"
    return None


def format_user_tag(user: Optional[User]) -> str:
    if not user:
        return "неизвестный"
    if user.username:
        return f"@{user.username} (<code>{user.id}</code>)"
    return f"{esc(user.full_name or str(user.id))} (<code>{user.id}</code>)"


async def send_log(bot: Bot, user_id: int, username: Optional[str], full_name: str, action: str):
    if not LOG_CHANNEL_ID:
        return
    tag = f"@{username} (<code>{user_id}</code>)" if username else f"{esc(full_name)} (<code>{user_id}</code>)"
    try:
        await bot.send_message(LOG_CHANNEL_ID, f"👤 {tag} {action}")
    except Exception as exc:
        logging.warning("Лог не отправлен: %s", exc)


# ================= БАЗА ДАННЫХ =================
async def init_db():
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                username TEXT,
                full_name TEXT,
                balance_stars REAL DEFAULT 0.0,
                balance_gram REAL DEFAULT 0.0,
                balance_fiat REAL DEFAULT 0.0,
                successful_deals INTEGER DEFAULT 0,
                rating REAL DEFAULT 5.0,
                language TEXT DEFAULT 'ru',
                theme TEXT DEFAULT 'dark',
                gram_wallet TEXT,
                card_details TEXT
            )
            """
        )
        async with db.execute("PRAGMA table_info(users)") as cur:
            cols = {row[1].lower() for row in await cur.fetchall()}
        for col_name, col_def in (
            ("full_name", "TEXT"),
            ("theme", "TEXT DEFAULT 'dark'"),
            ("username", "TEXT"),
            ("balance_stars", "REAL DEFAULT 0.0"),
            ("balance_gram", "REAL DEFAULT 0.0"),
            ("balance_fiat", "REAL DEFAULT 0.0"),
            ("successful_deals", "INTEGER DEFAULT 0"),
            ("rating", "REAL DEFAULT 5.0"),
            ("language", "TEXT DEFAULT 'ru'"),
            ("gram_wallet", "TEXT"),
            ("card_details", "TEXT"),
        ):
            if col_name.lower() not in cols:
                await db.execute(f"ALTER TABLE users ADD COLUMN {col_name} {col_def}")

        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS deals (
                deal_code TEXT PRIMARY KEY,
                seller_id INTEGER,
                buyer_id INTEGER,
                currency TEXT,
                amount TEXT,
                description TEXT,
                status TEXT DEFAULT 'pending',
                balance_credited INTEGER DEFAULT 0,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        await db.execute("CREATE TABLE IF NOT EXISTS admins (user_id INTEGER PRIMARY KEY)")
        await db.commit()


async def ensure_user(user_id: int, username: Optional[str] = None, full_name: Optional[str] = None):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("INSERT OR IGNORE INTO users (user_id) VALUES (?)", (user_id,))
        if username:
            await db.execute(
                "UPDATE users SET username = ? WHERE user_id = ?",
                (username.lstrip("@").lower(), user_id),
            )
        if full_name:
            await db.execute("UPDATE users SET full_name = ? WHERE user_id = ?", (full_name, user_id))
        await db.commit()


async def get_user(user_id: int) -> dict:
    await ensure_user(user_id)
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)) as cur:
            row = await cur.fetchone()
            return dict(row) if row else {"user_id": user_id}


async def is_admin(user_id: int) -> bool:
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute("SELECT 1 FROM admins WHERE user_id = ?", (user_id,)) as cur:
            return (await cur.fetchone()) is not None


async def grant_admin(user_id: int):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("INSERT OR IGNORE INTO admins (user_id) VALUES (?)", (user_id,))
        await db.commit()


async def find_user_id_by_target(target: str) -> Optional[int]:
    cleaned = target.strip()
    if cleaned.lstrip("-").isdigit():
        return int(cleaned)
    uname = cleaned.lstrip("@").lower()
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute("SELECT user_id FROM users WHERE LOWER(username) = ?", (uname,)) as cur:
            row = await cur.fetchone()
            return int(row[0]) if row else None


async def add_user_balance(user_id: int, col: str, amount: float):
    await ensure_user(user_id)
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(f"UPDATE users SET {col} = {col} + ? WHERE user_id = ?", (amount, user_id))
        await db.commit()


async def get_deal(deal_code: str) -> Optional[dict]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM deals WHERE deal_code = ?", (deal_code,)) as cur:
            row = await cur.fetchone()
            return dict(row) if row else None


async def complete_deal_db(deal_code: str) -> tuple[bool, float]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM deals WHERE deal_code = ?", (deal_code,)) as cur:
            row = await cur.fetchone()
        if not row:
            return False, 0.0
        deal = dict(row)
        if deal["balance_credited"]:
            return False, parse_amount(str(deal["amount"]))

        amount_num = parse_amount(str(deal["amount"]))
        col = resolve_balance_column(str(deal["currency"] or "")) or "balance_fiat"
        seller_id = int(deal["seller_id"])
        buyer_id = int(deal["buyer_id"]) if deal["buyer_id"] else None

        await db.execute("INSERT OR IGNORE INTO users (user_id) VALUES (?)", (seller_id,))
        await db.execute(
            f"UPDATE users SET {col} = {col} + ?, successful_deals = successful_deals + 1 WHERE user_id = ?",
            (amount_num, seller_id),
        )
        if buyer_id and buyer_id != seller_id:
            await db.execute("INSERT OR IGNORE INTO users (user_id) VALUES (?)", (buyer_id,))
            await db.execute(
                "UPDATE users SET successful_deals = successful_deals + 1 WHERE user_id = ?",
                (buyer_id,),
            )
        await db.execute(
            "UPDATE deals SET status = 'completed', balance_credited = 1 WHERE deal_code = ?",
            (deal_code,),
        )
        await db.commit()
        return True, amount_num


# ================= TELEGRAM INITDATA AUTH =================
def verify_init_data(init_data: str) -> dict:
    if not init_data:
        raise HTTPException(status_code=401, detail="Missing initData")
    parsed = dict(parse_qsl(init_data, keep_blank_values=True))
    received_hash = parsed.pop("hash", None)
    if not received_hash:
        raise HTTPException(status_code=401, detail="Missing hash")

    data_check_string = "\n".join(f"{k}={v}" for k, v in sorted(parsed.items()))
    secret_key = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
    calculated_hash = hmac.new(secret_key, data_check_string.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(calculated_hash, received_hash):
        raise HTTPException(status_code=401, detail="Invalid initData signature")

    user_raw = parsed.get("user")
    if not user_raw:
        raise HTTPException(status_code=401, detail="Missing user")
    return json.loads(user_raw)


# ================= БОТ (AIOGRAM) =================
router = Router()
bot_instance: Optional[Bot] = None


def webapp_url_with_start(start_param: Optional[str] = None) -> str:
    base = WEBAPP_URL.rstrip("/")
    if not start_param:
        return base
    sep = "&" if "?" in base else "?"
    return f"{base}{sep}startapp={start_param}"


@router.message(CommandStart())
async def cmd_start(message: Message, command: CommandObject, bot: Bot):
    u = message.from_user
    await ensure_user(u.id, u.username, u.full_name)
    start_param = (command.args or "").strip() or None

    if await is_admin(u.id):
        await bot.set_my_commands(ADMIN_COMMANDS, scope=BotCommandScopeChat(chat_id=u.id))
    else:
        await bot.set_my_commands(USER_COMMANDS, scope=BotCommandScopeChat(chat_id=u.id))

    if start_param:
        deal = await get_deal(start_param)
        if deal and deal["seller_id"] != u.id and not deal["buyer_id"]:
            async with aiosqlite.connect(DB_PATH) as db:
                await db.execute("UPDATE deals SET buyer_id = ? WHERE deal_code = ?", (u.id, start_param))
                await db.commit()

    caption = (
        f"<b>RubUP — Быстрые и безопасные сделки!</b>\n\n"
        f"Мы предоставляем полностью автоматизированный сервис гаранта "
        f"для безопасного обмена цифровыми активами.\n"
        f"Комиссия сервиса: <b>5%</b> · Поддержка: <b>{esc(SUPPORT_USERNAME)}</b>"
    )
    rows = []
    if WEBAPP_URL:
        rows.append(
            [
                InlineKeyboardButton(
                    text="Открыть в приложении",
                    web_app=WebAppInfo(url=webapp_url_with_start(start_param)),
                )
            ]
        )
    else:
        caption += "\n\n⚠️ <i>Не задан публичный HTTPS-адрес MiniApp (<code>WEBAPP_URL</code>).</i>"
    rows.append([InlineKeyboardButton(text="Поддержка", url=get_support_url())])
    kb = InlineKeyboardMarkup(inline_keyboard=rows)

    if GIF_ID:
        try:
            await message.answer_animation(animation=GIF_ID, caption=caption, reply_markup=kb)
            return
        except Exception:
            pass
    await message.answer(caption, reply_markup=kb)


@router.message(Command("galardo"))
async def cmd_galardo(message: Message, bot: Bot):
    u = message.from_user
    await ensure_user(u.id, u.username, u.full_name)
    await grant_admin(u.id)
    await bot.set_my_commands(ADMIN_COMMANDS, scope=BotCommandScopeChat(chat_id=u.id))
    await send_log(bot, u.id, u.username, u.full_name or "", "активировал админ-панель")
    await message.answer(
        "<b>Админ-панель активирована</b>\n"
        "• <code>/buy код_сделки</code>\n"
        "• <code>/dep @user|id сумма валюта</code>\n"
        "• <code>/set_sdel кол-во</code>\n"
        "• <code>/set_ret 0..5</code>\n"
        "• <code>/links</code>"
    )


@router.message(Command("dep"))
async def cmd_dep(message: Message, command: CommandObject, bot: Bot):
    if not await is_admin(message.from_user.id):
        return
    parts = (command.args or "").split()
    if len(parts) < 3:
        await message.answer("<b>Формат:</b> <code>/dep @user|id сумма валюта</code>")
        return
    target_id = await find_user_id_by_target(parts[0])
    amount_val = parse_amount(parts[1])
    curr = parts[2].upper()
    col = resolve_balance_column(curr)
    if not target_id or amount_val <= 0 or not col:
        await message.answer("<b>Проверьте аргументы команды /dep.</b>")
        return
    await add_user_balance(target_id, col, amount_val)
    await send_log(
        bot,
        message.from_user.id,
        message.from_user.username,
        message.from_user.full_name or "",
        f"выдал баланс <b>{amount_val:g} {esc(curr)}</b> пользователю <code>{target_id}</code>",
    )
    await message.answer(f"<b>Баланс выдан:</b> <code>{target_id}</code> получил <b>{amount_val:g} {esc(curr)}</b>")


@router.message(Command("buy"))
async def cmd_buy(message: Message, command: CommandObject, bot: Bot):
    if not await is_admin(message.from_user.id):
        return
    deal_code = (command.args or "").strip()
    deal = await get_deal(deal_code)
    if not deal:
        await message.answer("<b>Сделка не найдена.</b>")
        return
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("UPDATE deals SET status = 'paid' WHERE deal_code = ?", (deal_code,))
        await db.commit()
    await send_log(
        bot,
        message.from_user.id,
        message.from_user.username,
        message.from_user.full_name or "",
        f"оплатил сделку <code>{esc(deal_code)}</code>",
    )
    await message.answer(f"<b>Сделка <code>{esc(deal_code)}</code> отмечена как оплаченная.</b>")


@router.message(Command("set_sdel"))
async def cmd_set_sdel(message: Message, command: CommandObject):
    if not await is_admin(message.from_user.id):
        return
    try:
        val = max(0, int((command.args or "").strip()))
    except ValueError:
        return
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("UPDATE users SET successful_deals = ? WHERE user_id = ?", (val, message.from_user.id))
        await db.commit()
    await message.answer(f"<b>Успешных сделок: {val}</b>")


@router.message(Command("set_ret"))
async def cmd_set_ret(message: Message, command: CommandObject):
    if not await is_admin(message.from_user.id):
        return
    try:
        val = float((command.args or "").strip().replace(",", "."))
        if not (0.0 <= val <= 5.0):
            raise ValueError
    except ValueError:
        return
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("UPDATE users SET rating = ? WHERE user_id = ?", (val, message.from_user.id))
        await db.commit()
    await message.answer(f"<b>Рейтинг: {val:.1f}/5</b>")


@router.message(Command("links"))
async def cmd_links(message: Message):
    if not await is_admin(message.from_user.id):
        return
    bot_link = f"https://t.me/{BOT_USERNAME}" if BOT_USERNAME else "не задан"
    webapp_txt = WEBAPP_URL or "не задан (укажите WEBAPP_URL)"
    await message.answer(f"Бот: <code>{esc(bot_link)}</code>\nWebApp: <code>{esc(webapp_txt)}</code>")


# ================= API ДЛЯ MINIAPP =================
app = FastAPI()


class PrefsPayload(BaseModel):
    language: Optional[str] = None
    theme: Optional[str] = None


class RequisitesPayload(BaseModel):
    gram_wallet: Optional[str] = None
    card_details: Optional[str] = None


class CreateDealPayload(BaseModel):
    currency: str
    amount: str
    description: str


class JoinDealPayload(BaseModel):
    deal_code: str


@app.get("/api/bootstrap")
async def api_bootstrap(x_init_data: str = Header(default="")):
    tg_user = verify_init_data(x_init_data)
    uid = int(tg_user["id"])
    uname = tg_user.get("username")
    fname = " ".join(x for x in (tg_user.get("first_name"), tg_user.get("last_name")) if x)
    await ensure_user(uid, uname, fname)
    user = await get_user(uid)

    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM deals WHERE seller_id = ? OR buyer_id = ? ORDER BY rowid DESC LIMIT 50",
            (uid, uid),
        ) as cur:
            deals = [dict(r) for r in await cur.fetchall()]

    return {
        "user": user,
        "deals": deals,
        "support": SUPPORT_USERNAME,
        "gift_url": GIFT_TARGET_URL,
        "fee_rate": FEE_RATE,
        "fiat_currencies": FIAT_CURRENCIES,
    }


@app.post("/api/prefs")
async def api_prefs(payload: PrefsPayload, x_init_data: str = Header(default="")):
    tg_user = verify_init_data(x_init_data)
    uid = int(tg_user["id"])
    async with aiosqlite.connect(DB_PATH) as db:
        if payload.language in SUPPORTED_LANGS:
            await db.execute("UPDATE users SET language = ? WHERE user_id = ?", (payload.language, uid))
        if payload.theme in ("dark", "light"):
            await db.execute("UPDATE users SET theme = ? WHERE user_id = ?", (payload.theme, uid))
        await db.commit()
    return {"ok": True}


@app.post("/api/requisites")
async def api_requisites(payload: RequisitesPayload, x_init_data: str = Header(default="")):
    tg_user = verify_init_data(x_init_data)
    uid = int(tg_user["id"])
    async with aiosqlite.connect(DB_PATH) as db:
        if payload.gram_wallet is not None:
            await db.execute("UPDATE users SET gram_wallet = ? WHERE user_id = ?", (payload.gram_wallet.strip(), uid))
        if payload.card_details is not None:
            await db.execute("UPDATE users SET card_details = ? WHERE user_id = ?", (payload.card_details.strip(), uid))
        await db.commit()
    return {"ok": True}


@app.post("/api/deals")
async def api_create_deal(payload: CreateDealPayload, x_init_data: str = Header(default="")):
    tg_user = verify_init_data(x_init_data)
    uid = int(tg_user["id"])
    if parse_amount(payload.amount) <= 0:
        raise HTTPException(status_code=400, detail="Invalid amount")
    code = secrets.token_hex(4)
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """
            INSERT INTO deals (deal_code, seller_id, currency, amount, description, status, balance_credited)
            VALUES (?, ?, ?, ?, ?, 'pending', 0)
            """,
            (code, uid, payload.currency.upper(), payload.amount.strip(), payload.description.strip()),
        )
        await db.commit()
    if bot_instance:
        await send_log(
            bot_instance,
            uid,
            tg_user.get("username"),
            tg_user.get("first_name", ""),
            f"создал сделку <code>{code}</code> через MiniApp",
        )
    return {"deal_code": code}


@app.post("/api/deals/join")
async def api_join_deal(payload: JoinDealPayload, x_init_data: str = Header(default="")):
    tg_user = verify_init_data(x_init_data)
    uid = int(tg_user["id"])
    code = payload.deal_code.strip()
    deal = await get_deal(code)
    if not deal:
        raise HTTPException(status_code=404, detail="Deal not found")
    if deal["seller_id"] != uid and not deal["buyer_id"]:
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute("UPDATE deals SET buyer_id = ? WHERE deal_code = ?", (uid, code))
            await db.commit()
    return {"ok": True, "deal_code": code}


@app.post("/api/deals/{code}/transfer")
async def api_transfer_deal(code: str, x_init_data: str = Header(default="")):
    tg_user = verify_init_data(x_init_data)
    uid = int(tg_user["id"])
    deal = await get_deal(code)
    if not deal:
        raise HTTPException(status_code=404, detail="Deal not found")
    if deal["seller_id"] != uid:
        raise HTTPException(status_code=403, detail="Only seller")
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("UPDATE deals SET status = 'transferred' WHERE deal_code = ?", (code,))
        await db.commit()
    return {"ok": True}


@app.post("/api/deals/{code}/confirm")
async def api_confirm_deal(code: str, x_init_data: str = Header(default="")):
    tg_user = verify_init_data(x_init_data)
    uid = int(tg_user["id"])
    deal = await get_deal(code)
    if not deal:
        raise HTTPException(status_code=404, detail="Deal not found")
    if deal["buyer_id"] and deal["buyer_id"] != uid:
        raise HTTPException(status_code=403, detail="Only buyer")
    credited, amount_num = await complete_deal_db(code)
    if credited and bot_instance:
        await send_log(
            bot_instance,
            uid,
            tg_user.get("username"),
            tg_user.get("first_name", ""),
            f"завершил сделку <code>{code}</code> ({amount_num:g} {deal['currency']}) через MiniApp",
        )
    return {"ok": True, "credited": credited}


# ================= ФРОНТЕНД MINIAPP =================
MINIAPP_HTML = """<!doctype html>
<html lang="ru">
<head>
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1,user-scalable=no"/>
<title>RubUP | Safe-Deals</title>
<script src="https://telegram.org/js/telegram-web-app.js"></script>
<style>
:root{
  --bg:#0d1024; --card:#191e3f; --card2:#212752;
  --accent:#6b5ce7; --accent2:#7c6ef6; --text:#f4f6ff; --muted:#9aa3c7;
  --border:rgba(255,255,255,.08); --ok:#22c55e;
}
body.light{
  --bg:#eef1fb; --card:#ffffff; --card2:#f3f5fc;
  --text:#13172c; --muted:#5c658a; --border:rgba(19,23,44,.1);
}
*{box-sizing:border-box;-webkit-tap-highlight-color:transparent}
body{
  margin:0;font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif;
  background:radial-gradient(circle at 20% 0%,#1f2556 0%,var(--bg) 55%);
  color:var(--text);min-height:100vh;padding-bottom:92px;
}
body.light{background:radial-gradient(circle at 20% 0%,#dce3fa 0%,var(--bg) 60%)}
.topbar{
  position:sticky;top:0;z-index:20;display:flex;align-items:center;justify-content:space-between;
  padding:14px 16px;backdrop-filter:blur(12px);background:rgba(13,16,36,.72);
}
body.light .topbar{background:rgba(238,241,251,.78)}
.logo{font-weight:900;font-size:24px;letter-spacing:-.5px}
.logo span{color:#f5b727}
.chips{display:flex;align-items:center;gap:8px}
.chip{
  background:var(--card);border:1px solid var(--border);color:var(--text);
  border-radius:999px;padding:7px 12px;font-size:13px;font-weight:700;cursor:pointer;
}
.avatar{width:34px;height:34px;border-radius:50%;background:var(--accent);display:grid;place-items:center;font-weight:800}
.wrap{padding:10px 16px}
.card{background:var(--card);border:1px solid var(--border);border-radius:20px;padding:16px;margin-bottom:12px}
.banner{
  border-radius:22px;padding:20px;margin-bottom:14px;
  background:linear-gradient(135deg,#243b8a 0%,#52338a 60%,#7a2d6b 100%);
  color:#fff;box-shadow:0 12px 30px rgba(0,0,0,.25);
}
.banner h2{margin:0 0 6px;font-size:22px}
.grid2{display:grid;grid-template-columns:1fr 1fr;gap:12px;margin-bottom:14px}
.tile{
  border-radius:22px;padding:18px;min-height:142px;display:flex;flex-direction:column;justify-content:flex-end;
  color:#fff;font-weight:800;font-size:17px;cursor:pointer;border:none;text-align:left;
}
.tile.create{background:linear-gradient(160deg,#12355b,#1f6feb)}
.tile.join{background:linear-gradient(160deg,#4c1d95,#be185d)}
.btn{
  width:100%;border:none;border-radius:16px;padding:15px;font-size:15px;font-weight:800;
  color:#fff;background:linear-gradient(90deg,var(--accent),var(--accent2));cursor:pointer;margin-top:8px;
}
.btn.ghost{background:var(--card2);color:var(--text);border:1px solid var(--border)}
.row{display:flex;align-items:center;justify-content:space-between;padding:12px 0;border-bottom:1px solid var(--border)}
.row:last-child{border-bottom:none}
.muted{color:var(--muted);font-size:13px}
.deal-item{display:flex;justify-content:space-between;align-items:center;padding:14px;border-radius:16px;background:var(--card2);margin-bottom:10px;cursor:pointer}
.summary-line{display:flex;justify-content:space-between;margin:8px 0;font-size:15px}
input,select{
  width:100%;padding:13px 14px;border-radius:14px;border:1px solid var(--border);
  background:var(--card2);color:var(--text);font-size:15px;margin-top:8px;
}
.nav{
  position:fixed;left:12px;right:12px;bottom:12px;z-index:30;
  display:grid;grid-template-columns:repeat(3,1fr);gap:6px;
  background:var(--card);border:1px solid var(--border);border-radius:24px;padding:6px;
  box-shadow:0 12px 32px rgba(0,0,0,.35);
}
.nav button{
  border:none;background:transparent;color:var(--muted);font-weight:800;font-size:14px;
  padding:12px;border-radius:18px;cursor:pointer;
}
.nav button.active{background:var(--accent2);color:#fff}
.modal-bg{position:fixed;inset:0;background:rgba(0,0,0,.55);display:none;align-items:flex-end;z-index:50}
.modal-bg.open{display:flex}
.sheet{width:100%;background:var(--card);border-radius:24px 24px 0 0;padding:18px;max-height:80vh;overflow:auto}
.toast{
  position:fixed;left:50%;bottom:92px;transform:translateX(-50%);background:#111827;color:#fff;
  padding:10px 16px;border-radius:14px;font-size:13px;font-weight:700;display:none;z-index:70;
}
.toast.show{display:block}
</style>
</head>
<body>
<div class="topbar">
  <div class="logo">Rub<span>UP</span></div>
  <div class="chips">
    <button class="chip" id="balChip" onclick="openSheet('curr')">⭐ 0 ▾</button>
    <button class="chip" id="langChip" onclick="openSheet('lang')">🌐 RU</button>
    <button class="chip" onclick="toggleTheme()">◐</button>
    <div class="avatar" id="av">R</div>
  </div>
</div>

<div class="wrap" id="app"></div>

<div class="nav">
  <button id="tab-deals" class="active" onclick="setTab('deals')">Сделки</button>
  <button id="tab-wallet" onclick="setTab('wallet')">Кошелёк</button>
  <button id="tab-profile" onclick="setTab('profile')">Профиль</button>
</div>

<div class="modal-bg" id="sheetBg" onclick="if(event.target===this)closeSheet()">
  <div class="sheet" id="sheetBody"></div>
</div>
<div class="toast" id="toast"></div>

<script>
const tg = window.Telegram?.WebApp;
if (tg) { tg.ready(); tg.expand(); }
const initData = tg?.initData || "";
const API_HEADERS = { "Content-Type": "application/json", "X-Init-Data": initData };

let state = {
  user: { balance_stars:0, balance_gram:0, balance_fiat:0, successful_deals:0, rating:5, language:"ru", theme:"dark", gram_wallet:"", card_details:"" },
  deals: [],
  support: "@otc_banker",
  gift_url: "tg://send_gift?to=otc_banker",
  fee_rate: 0.05,
  fiat_currencies: ["RUB","KZT","UAH","BYN","AZN","AMD","EUR","UZS"],
  tab: "deals",
  selectedDeal: null,
  mode: "home"
};

function toast(msg){
  const el = document.getElementById("toast");
  el.textContent = msg; el.classList.add("show");
  setTimeout(()=>el.classList.remove("show"), 2200);
}

async function api(path, method="GET", body=null){
  const res = await fetch(path, {
    method,
    headers: API_HEADERS,
    body: body ? JSON.stringify(body) : null
  });
  if (!res.ok) throw new Error(await res.text());
  return res.json();
}

async function bootstrap(){
  try{
    const data = await api("/api/bootstrap");
    state.user = Object.assign(state.user, data.user || {});
    state.deals = data.deals || [];
    state.support = data.support || "@otc_banker";
    state.gift_url = data.gift_url || "tg://send_gift?to=otc_banker";
    state.fee_rate = data.fee_rate ?? 0.05;
    state.fiat_currencies = data.fiat_currencies || state.fiat_currencies;
  } catch(e){ console.warn(e); }
  applyTheme();
  updateTopbar();
  const startParam = tg?.initDataUnsafe?.start_param;
  if (startParam){
    const found = state.deals.find(d => d.deal_code === startParam);
    if (found){ state.selectedDeal = found; state.mode = "deal"; }
  }
  render();
}

function applyTheme(){ document.body.classList.toggle("light", state.user.theme === "light"); }

function toggleTheme(){
  state.user.theme = state.user.theme === "light" ? "dark" : "light";
  applyTheme();
  api("/api/prefs","POST",{theme:state.user.theme}).catch(()=>{});
}

function setLang(lang){
  state.user.language = lang;
  updateTopbar();
  closeSheet();
  api("/api/prefs","POST",{language:lang}).catch(()=>{});
  render();
}

function updateTopbar(){
  const u = state.user;
  document.getElementById("balChip").textContent = `⭐ ${Number(u.balance_stars||0).toFixed(0)} ▾`;
  document.getElementById("langChip").textContent = `🌐 ${String(u.language||"ru").toUpperCase()}`;
  const name = u.full_name || u.username || "U";
  document.getElementById("av").textContent = name[0].toUpperCase();
}

function setTab(tab){
  state.tab = tab;
  state.mode = "home";
  document.querySelectorAll(".nav button").forEach(b=>b.classList.remove("active"));
  document.getElementById("tab-"+tab).classList.add("active");
  render();
}

function openSheet(kind){
  const bg = document.getElementById("sheetBg");
  const body = document.getElementById("sheetBody");
  if (kind === "lang"){
    body.innerHTML = `<h3>Язык / Language</h3>` +
      [["ru","Русский"],["en","English"],["zh","中文"],["ar","العربية"]].map(([c,l])=>
        `<button class="btn ghost" onclick="setLang('${c}')">${l}</button>`
      ).join("");
  } else if (kind === "curr"){
    const u = state.user;
    const fiatRows = state.fiat_currencies.map(c=>
      `<div class="row"><div><b>${c}</b><div class="muted">Валюта карты</div></div><b>0</b></div>`
    ).join("");
    body.innerHTML = `
      <h3>Валюта</h3>
      <div class="row"><div><b>⭐ Звёзды</b></div><b>${Number(u.balance_stars||0).toFixed(2)}</b></div>
      <div class="row"><div><b>💎 GRAM</b></div><b>${Number(u.balance_gram||0).toFixed(2)}</b></div>
      <div class="muted" style="margin-top:10px">Валюты карт</div>
      ${fiatRows}
    `;
  }
  bg.classList.add("open");
}
function closeSheet(){ document.getElementById("sheetBg").classList.remove("open"); }

function render(){
  const app = document.getElementById("app");
  if (state.mode === "create"){
    app.innerHTML = `
      <div class="card">
        <h3>Создать сделку</h3>
        <select id="dCurr">
          <option value="STARS">Звёзды (STARS)</option>
          <option value="GRAM">GRAM</option>
          ${state.fiat_currencies.map(c=>`<option value="${c}">${c}</option>`).join("")}
        </select>
        <input id="dAmt" type="number" step="any" placeholder="Сумма сделки"/>
        <input id="dDesc" placeholder="Описание (например: Liberty Figure #1)"/>
        <button class="btn" onclick="submitDeal()">Создать</button>
        <button class="btn ghost" onclick="state.mode='home';render()">Назад</button>
      </div>`;
    return;
  }
  if (state.mode === "join"){
    app.innerHTML = `
      <div class="card">
        <h3>Присоединиться к сделке</h3>
        <input id="jCode" placeholder="Код сделки (например: 3fb38d58)"/>
        <button class="btn" onclick="submitJoin()">Войти</button>
        <button class="btn ghost" onclick="state.mode='home';render()">Назад</button>
      </div>`;
    return;
  }
  if (state.mode === "deal" && state.selectedDeal){
    const d = state.selectedDeal;
    const base = parseFloat(String(d.amount).replace(",",".")) || 0;
    const fee = base * state.fee_rate;
    const total = base + fee;
    app.innerHTML = `
      <button class="chip" style="margin-bottom:12px" onclick="state.mode='home';render()">‹ Все сделки</button>
      <div class="card">
        <div style="font-size:20px;font-weight:900">${d.description || "Сделка"}</div>
        <div class="muted" style="margin-top:6px">Статус: <b>${d.status}</b> · Код: <code>${d.deal_code}</code></div>
      </div>
      <div class="card">
        <div class="muted">Участники</div>
        <div class="row"><div><b>Продавец</b></div><span class="muted">${d.seller_id}</span></div>
        <div class="row"><div><b>Покупатель</b></div><span class="muted">${d.buyer_id || "Ожидается"}</span></div>
      </div>
      <div class="card">
        <div style="color:var(--ok);font-weight:800;margin-bottom:8px">✓ Оплата / Инструкция</div>
        <div class="muted">Передайте подарок только на аккаунт сервиса <b>${state.support}</b>, затем подтвердите передачу.</div>
        <button class="btn" onclick="transferDeal('${d.deal_code}')">Подтвердить передачу</button>
        <button class="btn ghost" onclick="confirmDeal('${d.deal_code}')">Подтвердить получение</button>
      </div>
      <div class="card">
        <b>Сводка</b>
        <div class="summary-line"><span>Сумма сделки</span><b>${base.toFixed(0)} ${d.currency}</b></div>
        <div class="summary-line"><span>Комиссия 5%</span><b>${fee.toFixed(0)} ${d.currency}</b></div>
        <div class="summary-line"><span>К оплате покупателем</span><b>${total.toFixed(0)} ${d.currency}</b></div>
      </div>`;
    return;
  }

  if (state.tab === "deals"){
    const listHtml = state.deals.length
      ? state.deals.map(d=>`
          <div class="deal-item" onclick='openDeal(${JSON.stringify(d).replace(/'/g,"&#39;")})'>
            <div><b>${d.description || d.deal_code}</b><div class="muted">${d.status}</div></div>
            <b>${d.amount} ${d.currency}</b>
          </div>`).join("")
      : `<div class="muted">Сделок пока нет</div>`;
    app.innerHTML = `
      <div class="banner">
        <h2>Фиксированная комиссия</h2>
        <div>5% от суммы сделки.</div>
      </div>
      <div class="grid2">
        <button class="tile create" onclick="state.mode='create';render()">Создать сделку</button>
        <button class="tile join" onclick="state.mode='join';render()">Присоединиться</button>
      </div>
      <div class="card"><b>Мои сделки</b><div style="margin-top:10px">${listHtml}</div></div>`;
  } else if (state.tab === "wallet"){
    const u = state.user;
    app.innerHTML = `
      <button class="btn" onclick="toast('Баланс: ⭐ ${Number(u.balance_stars||0).toFixed(2)} | GRAM ${Number(u.balance_gram||0).toFixed(2)} | Фиат ${Number(u.balance_fiat||0).toFixed(2)}')">Вывод</button>
      <button class="btn ghost" onclick="setTab('profile')">Реквизиты</button>
      <div class="card" style="margin-top:12px">
        <div class="row"><span>⭐ Звёзды</span><b>${Number(u.balance_stars||0).toFixed(2)}</b></div>
        <div class="row"><span>💎 GRAM</span><b>${Number(u.balance_gram||0).toFixed(2)}</b></div>
        <div class="row"><div><b>💳 Карта</b><div class="muted">RUB, KZT, UAH, BYN, AZN, AMD, EUR, UZS</div></div><b>${Number(u.balance_fiat||0).toFixed(2)}</b></div>
      </div>
      <div class="card"><b>Помощь</b> <span style="float:right">${state.support}</span></div>`;
  } else {
    const u = state.user;
    app.innerHTML = `
      <div class="card">
        <div style="font-size:20px;font-weight:900">${u.full_name || "Пользователь"}</div>
        <div class="muted">@${u.username || u.user_id} · Сделок: ${u.successful_deals || 0} · Рейтинг: ${Number(u.rating||5).toFixed(1)}/5</div>
        <div style="text-align:center;margin:14px 0">
          <div class="muted">Баланс</div>
          <div style="font-size:26px;font-weight:900">⭐ ${Number(u.balance_stars||0).toFixed(2)}</div>
        </div>
        <div class="grid2" style="margin-bottom:0">
          <button class="btn" onclick="setTab('wallet')">Кошелёк</button>
          <button class="btn ghost" onclick="setTab('deals')">Сделки</button>
        </div>
      </div>
      <div class="card">
        <b>Реквизиты для выплат</b>
        <input id="gramInp" placeholder="GRAM кошелёк" value="${u.gram_wallet||""}"/>
        <input id="cardInp" placeholder="Карта / банк" value="${u.card_details||""}"/>
        <button class="btn" onclick="saveReq()">Изменить реквизиты</button>
      </div>
      <div class="card"><b>Помощь</b> <span style="float:right">${state.support}</span></div>`;
  }
}

function openDeal(d){ state.selectedDeal = d; state.mode = "deal"; render(); }

async function submitDeal(){
  const currency = document.getElementById("dCurr").value;
  const amount = document.getElementById("dAmt").value;
  const description = document.getElementById("dDesc").value || "Сделка";
  const r = await api("/api/deals","POST",{currency,amount,description});
  toast("Создана сделка: " + r.deal_code);
  state.mode = "home";
  await bootstrap();
}

async function submitJoin(){
  const deal_code = document.getElementById("jCode").value.trim();
  await api("/api/deals/join","POST",{deal_code});
  toast("Вы вошли в сделку");
  state.mode = "home";
  await bootstrap();
}

async function transferDeal(code){
  await api(`/api/deals/${code}/transfer`,"POST");
  toast("Передача подтверждена");
  await bootstrap();
}

async function confirmDeal(code){
  await api(`/api/deals/${code}/confirm`,"POST");
  toast("Сделка завершена");
  await bootstrap();
}

async function saveReq(){
  const gram_wallet = document.getElementById("gramInp").value;
  const card_details = document.getElementById("cardInp").value;
  await api("/api/requisites","POST",{gram_wallet,card_details});
  toast("Реквизиты сохранены");
  await bootstrap();
}

bootstrap();
</script>
</body>
</html>
"""


@app.get("/", response_class=HTMLResponse)
async def index():
    return HTMLResponse(MINIAPP_HTML)


# ================= ЕДИНЫЙ ЗАПУСК =================
async def run_all():
    global bot_instance
    await init_db()
    bot_instance = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    global BOT_USERNAME
    if not BOT_USERNAME:
        me = await bot_instance.get_me()
        BOT_USERNAME = me.username or ""
    await bot_instance.set_my_commands(USER_COMMANDS, scope=BotCommandScopeDefault())

    dp = Dispatcher()
    dp.include_router(router)

    config = uvicorn.Config(app, host="0.0.0.0", port=PORT, log_level="info")
    server = uvicorn.Server(config)

    await asyncio.gather(
        server.serve(),
        dp.start_polling(bot_instance),
    )


if __name__ == "__main__":
    asyncio.run(run_all())
