"""
Traffic Black Box v3 — умная админ-панель + обязательная подписка на каналы
Запуск: python bot.py
"""

import asyncio
import html
import json
import logging
import os
import random
import re
import sqlite3
from datetime import datetime, timedelta
from typing import Optional

import aiosqlite
from aiohttp import web
from aiogram import Bot, Dispatcher, Router, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ChatMemberStatus
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import CommandStart, Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import StatesGroup, State
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton,
    BotCommand, LinkPreviewOptions
)

# ════════════════════════════════════════════════════════════
# КОНФИГ
# ════════════════════════════════════════════════════════════
BOT_TOKEN = os.getenv("BOT_TOKEN", "8787962487:AAGtuWeqQArX4_SYDp5JkgZktW6JiWFQSSI")
ADMIN_IDS = {43741365, 8880647360}
DB_PATH = os.getenv("DB_PATH", "blackbox.db")
TIKTOK_CHANNEL = "@portalnr"

CPM = 1.0
MIN_VIEWS = 500
MAX_VIEWS = 500000
MAX_VIDEOS_PER_DAY = 3
MIN_WITHDRAW = 5.0
REFERRAL_BONUS = 0.5
REFERRER_MIN_AGE_MIN = 5
WITHDRAWAL_COOLDOWN_HOURS = 0
CAPTCHA_MAX_ATTEMPTS = 5


def is_admin(uid: int) -> bool:
    return uid in ADMIN_IDS


# ════════════════════════════════════════════════════════════
# БАЗА ДАННЫХ
# ════════════════════════════════════════════════════════════
SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    user_id INTEGER PRIMARY KEY, username TEXT, first_name TEXT,
    referrer_id INTEGER, balance REAL DEFAULT 0.0, total_earned REAL DEFAULT 0.0,
    referrals_count INTEGER DEFAULT 0, tiktok_count INTEGER DEFAULT 0,
    created_at TEXT, is_banned INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS referrals (
    id INTEGER PRIMARY KEY AUTOINCREMENT, referrer_id INTEGER NOT NULL,
    referred_id INTEGER NOT NULL UNIQUE, bonus REAL DEFAULT 0.5, created_at TEXT
);
CREATE TABLE IF NOT EXISTS withdrawals (
    id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, amount REAL NOT NULL,
    method TEXT NOT NULL, wallet TEXT NOT NULL, status TEXT DEFAULT 'pending',
    created_at TEXT, processed_at TEXT, admin_comment TEXT
);
CREATE TABLE IF NOT EXISTS tiktok_submissions (
    id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, video_url TEXT NOT NULL,
    video_id TEXT, status TEXT DEFAULT 'pending', views_count INTEGER DEFAULT 0,
    bonus_viral INTEGER DEFAULT 0, bonus_quality INTEGER DEFAULT 0,
    final_payout REAL DEFAULT 0, admin_comment TEXT, submitted_at TEXT,
    verified_at TEXT, screenshot_id TEXT
);
CREATE TABLE IF NOT EXISTS transactions (
    id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, type TEXT NOT NULL,
    amount REAL NOT NULL, meta TEXT, created_at TEXT
);
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS captcha_pending (
    user_id INTEGER PRIMARY KEY, referrer_id INTEGER, question TEXT,
    answer INTEGER, options TEXT, attempts INTEGER DEFAULT 0, created_at TEXT
);
CREATE TABLE IF NOT EXISTS required_channels (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id TEXT NOT NULL,
    title TEXT NOT NULL,
    invite_link TEXT,
    created_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_ref ON referrals(referrer_id);
CREATE INDEX IF NOT EXISTS idx_tk_user ON tiktok_submissions(user_id);
CREATE INDEX IF NOT EXISTS idx_tk_status ON tiktok_submissions(status);
"""


def now_iso() -> str:
    return datetime.now().isoformat()


async def init_db():
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("PRAGMA journal_mode=WAL")
        await db.executescript(SCHEMA)
        await db.commit()


async def reload_settings():
    global CPM, MIN_VIEWS, MAX_VIEWS, MAX_VIDEOS_PER_DAY, MIN_WITHDRAW, REFERRAL_BONUS
    global REFERRER_MIN_AGE_MIN, WITHDRAWAL_COOLDOWN_HOURS
    try:
        async with aiosqlite.connect(DB_PATH) as db:
            async with db.execute("SELECT key, value FROM settings") as cur:
                rows = dict(await cur.fetchall())
        if "cpm" in rows: CPM = float(rows["cpm"])
        if "min_views" in rows: MIN_VIEWS = int(rows["min_views"])
        if "max_views" in rows: MAX_VIEWS = int(rows["max_views"])
        if "max_videos_per_day" in rows: MAX_VIDEOS_PER_DAY = int(rows["max_videos_per_day"])
        if "min_withdraw" in rows: MIN_WITHDRAW = float(rows["min_withdraw"])
        if "referral_bonus" in rows: REFERRAL_BONUS = float(rows["referral_bonus"])
        if "referrer_min_age_min" in rows: REFERRER_MIN_AGE_MIN = int(rows["referrer_min_age_min"])
        if "withdrawal_cooldown_hours" in rows: WITHDRAWAL_COOLDOWN_HOURS = int(rows["withdrawal_cooldown_hours"])
    except Exception:
        pass


async def save_setting(key: str, value: str) -> bool:
    allowed = {
        "cpm", "min_views", "max_views", "max_videos_per_day", "min_withdraw",
        "referral_bonus", "referrer_min_age_min", "withdrawal_cooldown_hours"
    }
    if key not in allowed:
        return False
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)", (key, str(value)))
        await db.commit()
    await reload_settings()
    return True


# ════════════════════════════════════════════════════════════
# ОБЯЗАТЕЛЬНЫЕ КАНАЛЫ
# ════════════════════════════════════════════════════════════
async def get_required_channels():
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM required_channels ORDER BY id") as cur:
            return [dict(r) for r in await cur.fetchall()]


async def add_required_channel(chat_id: str, title: str, invite_link: str = None) -> int:
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "INSERT INTO required_channels(chat_id, title, invite_link, created_at) VALUES(?,?,?,?)",
            (chat_id, title, invite_link, now_iso())
        )
        await db.commit()
        return cur.lastrowid


async def remove_required_channel(cid: int):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("DELETE FROM required_channels WHERE id=?", (cid,))
        await db.commit()


async def check_subscriptions(bot: Bot, user_id: int) -> list:
    channels = await get_required_channels()
    not_subbed = []
    for ch in channels:
        try:
            chat_id = int(ch["chat_id"]) if ch["chat_id"].lstrip("-").isdigit() else ch["chat_id"]
            member = await bot.get_chat_member(chat_id, user_id)
            if member.status not in (ChatMemberStatus.MEMBER, ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.CREATOR):
                not_subbed.append(ch)
        except TelegramBadRequest:
            not_subbed.append(ch)
        except Exception:
            not_subbed.append(ch)
    return not_subbed


def subscription_kb(not_subbed):
    rows = []
    for ch in not_subbed:
        link = ch.get("invite_link")
        if link:
            rows.append([InlineKeyboardButton(text=f"📢 {ch['title']}", url=link)])
        elif str(ch["chat_id"]).startswith("@"):
            rows.append([InlineKeyboardButton(text=f"📢 {ch['title']}", url=f"https://t.me/{ch['chat_id'][1:]}")])
    rows.append([InlineKeyboardButton(text="✅ Я подписался", callback_data="sub:check")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


# ════════════════════════════════════════════════════════════
# CRUD ПОЛЬЗОВАТЕЛЕЙ / РЕФЕРАЛОВ / ВЫВОДОВ / TIKTOK
# ════════════════════════════════════════════════════════════
async def get_user(uid: int) -> Optional[dict]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM users WHERE user_id=?", (uid,)) as cur:
            row = await cur.fetchone()
            return dict(row) if row else None


async def create_user(uid: int, username: str, first_name: str, referrer_id=None):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "INSERT OR IGNORE INTO users(user_id,username,first_name,referrer_id,created_at) VALUES(?,?,?,?,?)",
            (uid, username or "", first_name or "", referrer_id, now_iso())
        )
        await db.commit()


async def add_balance(uid: int, delta: float, tx_type: str, meta: dict = None):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE users SET balance = balance + ?, total_earned = total_earned + ? WHERE user_id=?",
            (delta, delta if delta > 0 else 0, uid)
        )
        await db.execute(
            "INSERT INTO transactions(user_id,type,amount,meta,created_at) VALUES(?,?,?,?,?)",
            (uid, tx_type, delta, json.dumps(meta or {}, ensure_ascii=False), now_iso())
        )
        await db.commit()


async def log_tx(uid: int, tx_type: str, amount: float, meta: dict = None):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "INSERT INTO transactions(user_id,type,amount,meta,created_at) VALUES(?,?,?,?,?)",
            (uid, tx_type, amount, json.dumps(meta or {}, ensure_ascii=False), now_iso())
        )
        await db.commit()


async def refund_balance(uid: int, amount: float, meta: dict = None):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("UPDATE users SET balance = balance + ? WHERE user_id=?", (amount, uid))
        await db.execute(
            "INSERT INTO transactions(user_id,type,amount,meta,created_at) VALUES(?,?,?,?,?)",
            (uid, "withdraw_refund", amount, json.dumps(meta or {}, ensure_ascii=False), now_iso())
        )
        await db.commit()


async def register_referral(referrer_id: int, referred_id: int, bonus: float) -> bool:
    if referrer_id == referred_id:
        return False
    async with aiosqlite.connect(DB_PATH) as db:
        try:
            await db.execute(
                "INSERT INTO referrals(referrer_id,referred_id,bonus,created_at) VALUES(?,?,?,?)",
                (referrer_id, referred_id, bonus, now_iso())
            )
            await db.execute("UPDATE users SET referrals_count = referrals_count + 1 WHERE user_id=?", (referrer_id,))
            await db.commit()
            return True
        except sqlite3.IntegrityError:
            return False


async def get_top_refs(limit=10):
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT user_id, username, first_name, referrals_count, total_earned "
            "FROM users WHERE referrals_count > 0 ORDER BY referrals_count DESC LIMIT ?", (limit,)
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]


async def create_withdrawal(uid: int, amount: float, method: str, wallet: str) -> int:
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "INSERT INTO withdrawals(user_id,amount,method,wallet,status,created_at) VALUES(?,?,?,?,?,?)",
            (uid, amount, method, wallet, "pending", now_iso())
        )
        wid = cur.lastrowid
        await db.execute("UPDATE users SET balance = balance - ? WHERE user_id=?", (amount, uid))
        await db.commit()
        return wid


async def get_withdrawal(wid: int):
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM withdrawals WHERE id=?", (wid,)) as cur:
            row = await cur.fetchone()
            return dict(row) if row else None


async def set_wd_status(wid: int, status: str, comment: str = None):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE withdrawals SET status=?, admin_comment=?, processed_at=? WHERE id=?",
            (status, comment, now_iso(), wid)
        )
        await db.commit()


async def get_pending_withdrawals(limit=20):
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM withdrawals WHERE status='pending' ORDER BY id DESC LIMIT ?", (limit,)
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]


async def has_pending_withdrawal(uid: int) -> bool:
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute("SELECT 1 FROM withdrawals WHERE user_id=? AND status='pending'", (uid,)) as cur:
            return await cur.fetchone() is not None


async def create_tiktok(uid: int, url: str, vid: str, screenshot_id: str) -> int:
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "INSERT INTO tiktok_submissions(user_id,video_url,video_id,submitted_at,screenshot_id,status) VALUES(?,?,?,?,?,?)",
            (uid, url, vid, now_iso(), screenshot_id, "pending")
        )
        tid = cur.lastrowid
        await db.execute("UPDATE users SET tiktok_count = tiktok_count + 1 WHERE user_id=?", (uid,))
        await db.commit()
        return tid


async def get_tiktok(tid: int):
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM tiktok_submissions WHERE id=?", (tid,)) as cur:
            row = await cur.fetchone()
            return dict(row) if row else None


async def update_tiktok(tid: int, **fields):
    if not fields:
        return
    cols = ", ".join(f"{k}=?" for k in fields)
    vals = list(fields.values()) + [tid]
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(f"UPDATE tiktok_submissions SET {cols} WHERE id=?", vals)
        await db.commit()


async def get_pending_tiktoks(limit=20):
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM tiktok_submissions WHERE status='pending' ORDER BY id DESC LIMIT ?", (limit,)
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]


async def count_tiktok_today(uid: int) -> int:
    since = (datetime.now() - timedelta(hours=24)).isoformat()
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            "SELECT COUNT(*) FROM tiktok_submissions WHERE user_id=? AND submitted_at>?", (uid, since)
        ) as cur:
            row = await cur.fetchone()
            return row[0] if row else 0


async def video_exists(vid: str) -> bool:
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute("SELECT 1 FROM tiktok_submissions WHERE video_id=?", (vid,)) as cur:
            return await cur.fetchone() is not None


async def get_user_tk_stats(uid: int):
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT COUNT(*) as cnt, COALESCE(SUM(views_count),0) as views, COALESCE(SUM(final_payout),0) as paid "
            "FROM tiktok_submissions WHERE user_id=? AND status='approved'", (uid,)
        ) as cur:
            row = await cur.fetchone()
            return dict(row) if row else {"cnt": 0, "views": 0, "paid": 0.0}


async def get_best_video(uid: int):
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM tiktok_submissions WHERE user_id=? AND status='approved' ORDER BY views_count DESC LIMIT 1",
            (uid,)
        ) as cur:
            row = await cur.fetchone()
            return dict(row) if row else None


async def get_admin_stats():
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        out = {}
        for key, q in [
            ("users", "SELECT COUNT(*) FROM users"),
            ("banned", "SELECT COUNT(*) FROM users WHERE is_banned=1"),
            ("total_balance", "SELECT COALESCE(SUM(balance),0) FROM users"),
            ("paid_out", "SELECT COALESCE(SUM(amount),0) FROM withdrawals WHERE status='approved'"),
            ("tiktok_paid", "SELECT COALESCE(SUM(final_payout),0) FROM tiktok_submissions WHERE status='approved'"),
            ("ref_paid", "SELECT COALESCE(SUM(bonus),0) FROM referrals"),
            ("pending_wd", "SELECT COUNT(*) FROM withdrawals WHERE status='pending'"),
            ("pending_tk", "SELECT COUNT(*) FROM tiktok_submissions WHERE status='pending'"),
        ]:
            async with db.execute(q) as cur:
                row = await cur.fetchone()
                out[key] = round(row[0], 2) if "SUM" in q else row[0]
        return out


async def get_user_history(uid: int, limit=20):
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM transactions WHERE user_id=? ORDER BY id DESC LIMIT ?", (uid, limit)
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]


async def find_user_by_username(username: str):
    username = username.lstrip("@").lower()
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM users WHERE LOWER(username)=?", (username,)) as cur:
            row = await cur.fetchone()
            return dict(row) if row else None


# ════════════════════════════════════════════════════════════
# КАПЧА
# ════════════════════════════════════════════════════════════
async def create_captcha(uid: int, ref_id: int):
    a, b = random.randint(2, 9), random.randint(2, 9)
    ans = a + b
    opts = {ans}
    while len(opts) < 4:
        opts.add(random.randint(2, 18))
    arr = list(opts)
    random.shuffle(arr)
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "INSERT OR REPLACE INTO captcha_pending(user_id,referrer_id,question,answer,options,attempts,created_at) "
            "VALUES(?,?,?,?,?,0,?)",
            (uid, ref_id, f"{a} + {b}", ans, json.dumps(arr), now_iso())
        )
        await db.commit()
    return f"{a} + {b}", arr


async def get_captcha(uid: int):
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM captcha_pending WHERE user_id=?", (uid,)) as cur:
            row = await cur.fetchone()
            return dict(row) if row else None


async def increment_captcha(uid: int) -> int:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("UPDATE captcha_pending SET attempts = attempts + 1 WHERE user_id=?", (uid,))
        await db.commit()
        async with db.execute("SELECT attempts FROM captcha_pending WHERE user_id=?", (uid,)) as cur:
            row = await cur.fetchone()
            return row[0] if row else 0


async def delete_captcha(uid: int):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("DELETE FROM captcha_pending WHERE user_id=?", (uid,))
        await db.commit()


async def check_referrer_age(ref_id: int) -> int:
    user = await get_user(ref_id)
    if not user or not user.get("created_at"):
        return 0
    try:
        created = datetime.fromisoformat(user["created_at"])
        return int((datetime.now() - created).total_seconds() / 60)
    except Exception:
        return 0


# ════════════════════════════════════════════════════════════
# FSM
# ════════════════════════════════════════════════════════════
class WD(StatesGroup):
    amount = State()
    method = State()
    wallet = State()
    confirm = State()


class TK(StatesGroup):
    url = State()
    screenshot = State()


class AdminTK(StatesGroup):
    views = State()
    reject_reason = State()


class AdminWD(StatesGroup):
    reject_reason = State()


class AdminBroadcast(StatesGroup):
    waiting = State()


class AdminChannel(StatesGroup):
    waiting_id = State()
    waiting_title = State()
    waiting_link = State()


class AdminUser(StatesGroup):
    waiting_query = State()
    waiting_amount = State()
    waiting_ban_id = State()
    waiting_unban_id = State()


class AdminSet(StatesGroup):
    waiting_key = State()
    waiting_value = State()


# ════════════════════════════════════════════════════════════
# ХЕЛПЕРЫ
# ════════════════════════════════════════════════════════════
NO_PREVIEW = LinkPreviewOptions(is_disabled=True)


def esc(s) -> str:
    return html.escape(str(s or ""))


def fmt(v: float) -> str:
    return f"{v:.2f}$"


def calc_payout(views: int, viral: int = 0, quality: int = 0) -> dict:
    if views < MIN_VIEWS:
        return {"base": 0.0, "bonus": 0.0, "final": 0.0, "bp": 0, "auto": 0}
    base = (views / 1000.0) * CPM
    auto = 20 if views >= 100_000 else 0
    bp = auto + (20 if viral else 0) + (10 if quality else 0)
    bonus = base * (bp / 100.0)
    return {
        "base": round(base, 2),
        "bonus": round(bonus, 2),
        "final": round(base + bonus, 2),
        "bp": bp,
        "auto": auto,
    }


TK_PATTERNS = [
    r"tiktok\.com/@[\w.\-]+/video/(\d+)",
    r"tiktok\.com/t/([a-zA-Z0-9]+)",
    r"vm\.tiktok\.com/([a-zA-Z0-9]+)",
    r"/video/(\d+)",
]


def is_tiktok_url(url: str) -> bool:
    return "tiktok.com" in url and url.startswith(("http://", "https://"))


def parse_video_id(url: str) -> str:
    for p in TK_PATTERNS:
        m = re.search(p, url)
        if m:
            return m.group(1)
    return url.rstrip("/").split("/")[-1][:40] or url[:40]


def validate_amount(text: str, mn: float, mx: float):
    try:
        v = float((text or "").replace(",", ".").strip())
    except ValueError:
        return False, "❌ Введи число, например: <code>12.50</code>"
    if v < mn:
        return False, f"❌ Минимум {fmt(mn)}"
    if v > mx + 0.001:
        return False, f"❌ Не больше баланса ({fmt(mx)})"
    return True, round(v, 2)


def validate_wallet(method: str, text: str):
    s = (text or "").strip()
    if method == "card":
        digits = re.sub(r"\D", "", s)
        if not (13 <= len(digits) <= 19):
            return False, "❌ Номер карты: 13–19 цифр"
        return True, s
    if method == "usdt":
        if len(s) < 20 or not re.match(r"^[a-zA-Z0-9]+$", s):
            return False, "❌ Похоже, это не USDT TRC20"
        return True, s
    if len(s) < 10:
        return False, "❌ Слишком короткий адрес"
    return True, s


async def notify_admins_text(bot: Bot, text: str, reply_markup=None):
    for aid in ADMIN_IDS:
        try:
            await bot.send_message(aid, text, reply_markup=reply_markup)
        except Exception:
            pass


async def notify_admins_photo(bot: Bot, photo_id: str, caption: str, reply_markup=None):
    for aid in ADMIN_IDS:
        try:
            await bot.send_photo(aid, photo_id, caption=caption, reply_markup=reply_markup)
        except Exception:
            try:
                await bot.send_message(aid, caption, reply_markup=reply_markup)
            except Exception:
                pass


# ════════════════════════════════════════════════════════════
# КЛАВИАТУРЫ
# ════════════════════════════════════════════════════════════
def kb(rows):
    return InlineKeyboardMarkup(inline_keyboard=rows)


def btn(text, data):
    return InlineKeyboardButton(text=text, callback_data=data)


def main_menu_kb():
    return kb([
        [btn("👤 Профиль", "menu:profile"), btn("🔗 Моя ссылка", "menu:ref")],
        [btn("💸 Вывод", "menu:withdraw"), btn("🎬 TikTok", "menu:tiktok")],
        [btn("🏆 Топ", "menu:top"), btn("ℹ️ Помощь", "menu:help")],
    ])


def back_kb():
    return kb([[btn("🔙 Назад", "menu:main")]])


def profile_back_kb():
    return kb([[btn("📋 История", "menu:history")], [btn("🔙 Назад", "menu:main")]])


def tiktok_menu_kb():
    return kb([
        [btn("📤 Отправить видео", "tk:send")],
        [btn("📖 Правила", "tk:rules")],
        [btn("🔙 Назад", "menu:main")],
    ])


def cancel_kb():
    return kb([[btn("❌ Отмена", "menu:main")]])


def methods_kb():
    return kb([
        [btn("💳 Карта", "wd:m:card"), btn("🪙 USDT TRC20", "wd:m:usdt")],
        [btn("₿ Crypto", "wd:m:crypto")],
        [btn("❌ Отмена", "menu:main")],
    ])


def confirm_kb():
    return kb([[btn("✅ Подтвердить", "wd:confirm")], [btn("❌ Отмена", "menu:main")]])


def captcha_kb(options):
    return kb([[btn(str(o), f"cap:{o}") for o in options]])


def admin_menu_kb():
    return kb([
        [btn("📊 Статистика", "admin:stats"), btn("💸 Выводы", "admin:wd")],
        [btn("🎬 TikTok", "admin:tk"), btn("⚙️ Настройки", "admin:settings")],
        [btn("📢 Каналы", "admin:channels"), btn("👥 Пользователи", "admin:users")],
        [btn("📢 Рассылка", "admin:broadcast"), btn("ℹ️ Помощь", "admin:help")],
        [btn("🔙 Назад", "menu:main")],
    ])


def admin_wd_kb(wid):
    return kb([[btn("✅ Одобрить", f"adwd:ok:{wid}"), btn("❌ Отклонить", f"adwd:no:{wid}")]])


def admin_tk_initial_kb(tid):
    return kb([[btn("✏️ Ввести просмотры", f"adtk:views:{tid}")], [btn("❌ Отклонить", f"adtk:no:{tid}")]])


def admin_tk_preview_kb(tid, sub):
    vl = "🔥 +20% ✓" if sub["bonus_viral"] else "🔥 +20%"
    ql = "💎 +10% ✓" if sub["bonus_quality"] else "💎 +10%"
    return kb([
        [btn("✅ Подтвердить", f"adtk:ok:{tid}")],
        [btn(vl, f"adtk:viral:{tid}"), btn(ql, f"adtk:quality:{tid}")],
        [btn("✏️ Изменить просмотры", f"adtk:views:{tid}")],
        [btn("❌ Отклонить", f"adtk:no:{tid}")],
    ])


# ════════════════════════════════════════════════════════════
# ТЕКСТЫ
# ════════════════════════════════════════════════════════════
def welcome_text() -> str:
    return (
        "🎁 <b>Traffic Black Box</b>\n"
        "━━━━━━━━━━━━━━━━━\n\n"
        "💸 <b>Два способа заработка:</b>\n"
        f"🔗 Рефералы — <b>{fmt(REFERRAL_BONUS)}</b> за друга\n"
        f"🎬 TikTok — <b>{CPM:.2f}$</b> за 1000 просмотров\n\n"
        "Выбери действие 👇"
    )


def captcha_text(question: str) -> str:
    return (
        "🤖 <b>Проверка на робота</b>\n"
        "━━━━━━━━━━━━━━━━━\n\n"
        f"Реши пример: <b>{question} = ?</b>\n\n"
        "Выбери правильный ответ 👇"
    )


def _tk_preview_text(sub, calc):
    parts = [f"📊 Просмотры: {sub['views_count']:,}", f"💵 База: {calc['base']:.2f}$"]
    if calc["bp"] > 0:
        line = f"🔥 Бонус: +{calc['bonus']:.2f}$ ({calc['bp']}%)"
        if calc["auto"]:
            line += f" [авто +{calc['auto']}%]"
        parts.append(line)
    parts.append("━━━━━━━━━━━━━━━━━")
    parts.append(f"💸 <b>ИТОГО: {calc['final']:.2f}$</b>")
    return f"💰 <b>Расчёт №{sub['id']}</b>\n━━━━━━━━━━━━━━━━━\n" + "\n".join(parts)


# ════════════════════════════════════════════════════════════
# РОУТЕР
# ════════════════════════════════════════════════════════════
router = Router()


# ── START + ОБЯЗАТЕЛЬНАЯ ПОДПИСКА ───────────────────────────
@router.message(CommandStart())
async def cmd_start(msg: Message, state: FSMContext):
    await state.clear()
    uid = msg.from_user.id
    parts = (msg.text or "").split(maxsplit=1)
    existing = await get_user(uid)

    if existing:
        if existing["is_banned"]:
            return await msg.answer("🚫 Аккаунт забанен.")
        not_subbed = await check_subscriptions(msg.bot, uid)
        if not_subbed:
            text = "📢 <b>Для использования бота подпишись на каналы:</b>\n\n" + \
                   "\n".join(f"• {esc(ch['title'])}" for ch in not_subbed)
            return await msg.answer(text, reply_markup=subscription_kb(not_subbed))
        await delete_captcha(uid)
        await msg.answer(welcome_text(), reply_markup=main_menu_kb())
        return

    referrer_id = None
    if len(parts) > 1 and parts[1].isdigit():
        cand = int(parts[1])
        if cand != uid:
            ref = await get_user(cand)
            if ref and not ref["is_banned"]:
                age = await check_referrer_age(cand)
                if age >= REFERRER_MIN_AGE_MIN:
                    referrer_id = cand

    if referrer_id:
        question, options = await create_captcha(uid, referrer_id)
        await msg.answer(captcha_text(question), reply_markup=captcha_kb(options))
        return

    await delete_captcha(uid)
    await create_user(uid, msg.from_user.username or "", msg.from_user.first_name or "", None)
    await msg.answer(welcome_text(), reply_markup=main_menu_kb())


@router.callback_query(F.data == "sub:check")
async def sub_check(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    uid = cb.from_user.id
    not_subbed = await check_subscriptions(cb.bot, uid)
    if not_subbed:
        text = "❌ <b>Ты ещё не подписан на:</b>\n\n" + \
               "\n".join(f"• {esc(ch['title'])}" for ch in not_subbed)
        try:
            await cb.message.edit_text(text, reply_markup=subscription_kb(not_subbed))
        except TelegramBadRequest:
            await cb.message.answer(text, reply_markup=subscription_kb(not_subbed))
        return await cb.answer("❌ Не все каналы пройдены", show_alert=True)
    await cb.message.edit_text(welcome_text(), reply_markup=main_menu_kb())
    await cb.answer("✅ Подписка подтверждена")


@router.message(Command("cancel"))
async def cmd_cancel(msg: Message, state: FSMContext):
    await state.clear()
    await msg.answer("❌ Отменено.", reply_markup=main_menu_kb())


# ── АДМИН-КОМАНДЫ ───────────────────────────────────────────
@router.message(Command("admin"))
async def cmd_admin(msg: Message, state: FSMContext):
    if not is_admin(msg.from_user.id):
        return
    await state.clear()
    await msg.answer("⚙️ <b>Админ-панель</b>", reply_markup=admin_menu_kb())


@router.message(Command("settings"))
async def cmd_settings(msg: Message, state: FSMContext):
    if not is_admin(msg.from_user.id):
        return
    await state.clear()
    channels = await get_required_channels()
    ch_list = "\n".join(f"• {esc(c['title'])} (<code>{esc(c['chat_id'])}</code>)" for c in channels) or "—"
    await msg.answer(
        f"⚙️ <b>Настройки</b>\n"
        f"━━━━━━━━━━━━━━━━━\n"
        f"💵 CPM: <b>{CPM:.2f}$</b>\n"
        f"📊 Мин. просмотров: <b>{MIN_VIEWS}</b>\n"
        f"📈 Макс. просмотров: <b>{MAX_VIEWS}</b>\n"
        f"⚡ Лимит видео/сутки: <b>{MAX_VIDEOS_PER_DAY}</b>\n"
        f"💸 Мин. вывод: <b>{fmt(MIN_WITHDRAW)}</b>\n"
        f"🔗 Бонус за реферала: <b>{fmt(REFERRAL_BONUS)}</b>\n"
        f"⏳ Мин. возраст реферера: <b>{REFERRER_MIN_AGE_MIN} мин</b>\n"
        f"⏱ Cooldown вывода: <b>{WITHDRAWAL_COOLDOWN_HOURS} ч</b>\n\n"
        f"📢 <b>Обязательные каналы:</b>\n{ch_list}"
    )


@router.message(Command("set"))
async def cmd_set(msg: Message, state: FSMContext):
    if not is_admin(msg.from_user.id):
        return
    await state.clear()
    parts = (msg.text or "").split()
    if len(parts) != 3:
        return await msg.answer("Использование: <code>/set key value</code>")
    key, value = parts[1].lower(), parts[2]
    try:
        float(value)
    except ValueError:
        return await msg.answer("❌ Значение должно быть числом")
    ok = await save_setting(key, value)
    if not ok:
        return await msg.answer(f"❌ Неизвестный ключ: <code>{esc(key)}</code>")
    await msg.answer(f"✅ <code>{esc(key)}</code> = <b>{esc(value)}</b>")


# ── КАПЧА ────────────────────────────────────────────────────
@router.callback_query(F.data.startswith("cap:"))
async def cap_answer(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    uid = cb.from_user.id
    try:
        answer = int(cb.data.split(":")[1])
    except (ValueError, IndexError):
        return await cb.answer("Ошибка", show_alert=True)

    captcha = await get_captcha(uid)
    if not captcha:
        await cb.answer("Капча устарела. Нажми /start", show_alert=True)
        try:
            await cb.message.delete()
        except Exception:
            pass
        return

    if answer != captcha["answer"]:
        attempts = await increment_captcha(uid)
        if attempts >= CAPTCHA_MAX_ATTEMPTS:
            await delete_captcha(uid)
            await cb.message.edit_text("❌ <b>Слишком много попыток</b>\n\nНажми /start чтобы попробовать снова.")
            return await cb.answer("Слишком много попыток", show_alert=True)
        question, options = await create_captcha(uid, captcha["referrer_id"])
        await cb.message.edit_text(
            f"❌ Неверно! Попытка {attempts}/{CAPTCHA_MAX_ATTEMPTS}\n\n" + captcha_text(question),
            reply_markup=captcha_kb(options)
        )
        return await cb.answer("❌ Неверно")

    ref_id = captcha["referrer_id"]
    await delete_captcha(uid)
    await create_user(uid, cb.from_user.username or "", cb.from_user.first_name or "", ref_id)

    if ref_id:
        ok = await register_referral(ref_id, uid, REFERRAL_BONUS)
        if ok:
            await add_balance(ref_id, REFERRAL_BONUS, "referral", {"from": uid})
            try:
                await cb.bot.send_message(
                    ref_id,
                    f"🎉 <b>Новый реферал!</b>\n"
                    f"👤 @{esc(cb.from_user.username or cb.from_user.first_name or str(uid))}\n"
                    f"+{fmt(REFERRAL_BONUS)} на баланс."
                )
            except Exception:
                pass

    not_subbed = await check_subscriptions(cb.bot, uid)
    if not_subbed:
        text = "📢 <b>Для использования бота подпишись на каналы:</b>\n\n" + \
               "\n".join(f"• {esc(ch['title'])}" for ch in not_subbed)
        await cb.message.edit_text(text, reply_markup=subscription_kb(not_subbed))
        return await cb.answer("✅ Проверка пройдена, подпишись на каналы")

    await cb.message.edit_text(welcome_text(), reply_markup=main_menu_kb())
    await cb.answer("✅ Проверка пройдена")


# ── МЕНЮ ─────────────────────────────────────────────────────
@router.callback_query(F.data == "menu:main")
async def menu_main(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    not_subbed = await check_subscriptions(cb.bot, cb.from_user.id)
    if not_subbed:
        text = "📢 <b>Подпишись на каналы:</b>\n\n" + "\n".join(f"• {esc(ch['title'])}" for ch in not_subbed)
        await cb.message.edit_text(text, reply_markup=subscription_kb(not_subbed))
        return await cb.answer()
    await cb.message.edit_text(welcome_text(), reply_markup=main_menu_kb())
    await cb.answer()


@router.callback_query(F.data == "menu:profile")
async def menu_profile(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    uid = cb.from_user.id
    user = await get_user(uid)
    if not user:
        return await cb.answer("Сначала нажми /start", show_alert=True)
    tk = await get_user_tk_stats(uid)
    best = await get_best_video(uid)
    best_line = f"\n   🏆 Лучшее: {best['views_count']:,} 👀 (+{best['final_payout']:.2f}$)" if best else ""
    text = (
        f"👤 <b>Профиль</b>\n━━━━━━━━━━━━━━━━━\n"
        f"🆔 ID: <code>{uid}</code>\n"
        f"💰 Баланс: <b>{fmt(user['balance'])}</b>\n"
        f"📊 Всего заработано: {fmt(user['total_earned'])}\n"
        f"👥 Рефералов: <b>{user['referrals_count']}</b>\n"
        f"🎬 Видео одобрено: <b>{tk['cnt']}</b>\n\n"
        f"📈 <b>Статистика TikTok</b>\n"
        f"   Просмотры: {tk['views']:,}\n"
        f"   CPM: {CPM:.2f}$\n"
        f"   Заработано: {fmt(tk['paid'])}{best_line}"
    )
    await cb.message.edit_text(text, reply_markup=profile_back_kb())
    await cb.answer()


@router.callback_query(F.data == "menu:history")
async def menu_history(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    rows = await get_user_history(cb.from_user.id, 20)
    if not rows:
        text = "📋 <b>История операций</b>\n━━━━━━━━━━━━━━━━━\n\nПока пусто."
    else:
        lines = ["📋 <b>История операций</b>", "━━━━━━━━━━━━━━━━━", ""]
        for r in rows:
            sign = "➕" if r["amount"] > 0 else "➖"
            date = r["created_at"][:16].replace("T", " ")
            lines.append(f"{sign} <b>{r['amount']:+.2f}$</b> · {r['type']} · {date}")
        text = "\n".join(lines)
    await cb.message.edit_text(text, reply_markup=profile_back_kb())
    await cb.answer()


@router.callback_query(F.data == "menu:ref")
async def menu_ref(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    uid = cb.from_user.id
    user = await get_user(uid)
    me = await cb.bot.get_me()
    link = f"https://t.me/{me.username}?start={uid}"
    text = (
        f"🔗 <b>Реферальная ссылка</b>\n━━━━━━━━━━━━━━━━━\n\n"
        f"<code>{link}</code>\n\n"
        f"📌 <b>Как это работает:</b>\n"
        f"1. Отправь ссылку другу\n"
        f"2. Друг нажмёт Start и пройдёт капчу\n"
        f"3. Тебе +{fmt(REFERRAL_BONUS)} 🎉\n\n"
        f"👥 Приглашено: <b>{user['referrals_count']}</b>"
    )
    share_url = f"https://t.me/share/url?url={link}&text=Зарабатывай+в+Traffic+Black+Box"
    keyboard = kb([
        [InlineKeyboardButton(text="📤 Поделиться", url=share_url)],
        [btn("🔙 Назад", "menu:main")],
    ])
    await cb.message.edit_text(text, reply_markup=keyboard, link_preview_options=NO_PREVIEW)
    await cb.answer()


@router.callback_query(F.data == "menu:top")
async def menu_top(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    top = await get_top_refs(10)
    if not top:
        text = "🏆 <b>Топ рефералов</b>\n━━━━━━━━━━━━━━━━━\n\nПока пусто."
    else:
        medals = ["🥇", "🥈", "🥉"]
        lines = ["🏆 <b>Топ-10 рефералов</b>", "━━━━━━━━━━━━━━━━━", ""]
        for i, u in enumerate(top):
            pre = medals[i] if i < 3 else f"{i+1}."
            name = f"@{esc(u['username'])}" if u["username"] else esc(u["first_name"] or f"id{u['user_id']}")
            lines.append(f"{pre} {name} — <b>{u['referrals_count']}</b> 👥 · {fmt(u['total_earned'])}")
        text = "\n".join(lines)
    await cb.message.edit_text(text, reply_markup=back_kb())
    await cb.answer()


@router.callback_query(F.data == "menu:help")
async def menu_help(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    text = (
        "ℹ️ <b>Как это работает</b>\n━━━━━━━━━━━━━━━━━\n\n"
        "🔗 <b>Рефералы</b>\n"
        f"• Приглашаешь друга → +{fmt(REFERRAL_BONUS)}\n"
        "• Друг проходит капчу → бонус зачисляется\n"
        "• Один друг = один бонус\n\n"
        "🎬 <b>TikTok трафик</b>\n"
        f"• {CPM:.2f}$ за 1000 просмотров\n"
        f"• Минимум {MIN_VIEWS} просмотров\n"
        "• Бонус +20% за 100k+ (авто)\n"
        f"• Лимит: {MAX_VIDEOS_PER_DAY} видео в сутки\n"
        f"• В описании: <b>{TIKTOK_CHANNEL}</b>\n"
        "• Проверка админом до 24ч\n\n"
        "💸 <b>Вывод</b>\n"
        f"• Минимум: {fmt(MIN_WITHDRAW)}\n"
        "• Методы: Карта / USDT / Crypto\n\n"
        "⚠️ Накрутка = бан без выплат"
    )
    await cb.message.edit_text(text, reply_markup=back_kb())
    await cb.answer()


# ── ВЫВОД ────────────────────────────────────────────────────
@router.callback_query(F.data == "menu:withdraw")
async def menu_withdraw(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    uid = cb.from_user.id
    not_subbed = await check_subscriptions(cb.bot, uid)
    if not_subbed:
        return await cb.answer("📢 Сначала подпишись на каналы!", show_alert=True)
    user = await get_user(uid)
    if user["is_banned"]:
        return await cb.answer("Аккаунт забанен", show_alert=True)
    if await has_pending_withdrawal(uid):
        return await cb.answer("⏳ Уже есть заявка в обработке", show_alert=True)
    if user["balance"] < MIN_WITHDRAW:
        need = MIN_WITHDRAW - user["balance"]
        need_refs = int(need / REFERRAL_BONUS) + 1 if REFERRAL_BONUS > 0 else 0
        await cb.message.edit_text(
            f"❌ <b>Недостаточно средств</b>\n━━━━━━━━━━━━━━━━━\n\n"
            f"💰 Баланс: {fmt(user['balance'])}\n"
            f"📊 Минимум: {fmt(MIN_WITHDRAW)}\n"
            f"🔗 Нужно ещё ~{fmt(need)} (~{need_refs} рефералов)",
            reply_markup=back_kb()
        )
        return await cb.answer()
    await state.set_state(WD.amount)
    await cb.message.edit_text(
        f"💸 <b>Вывод средств</b>\n━━━━━━━━━━━━━━━━━\n\n"
        f"💰 Доступно: <b>{fmt(user['balance'])}</b>\n"
        f"📊 Минимум: {fmt(MIN_WITHDRAW)}\n\nВведи сумму:",
        reply_markup=cancel_kb()
    )
    await cb.answer()


@router.message(WD.amount)
async def wd_amount(msg: Message, state: FSMContext):
    if (msg.text or "").startswith("/"):
        return
    user = await get_user(msg.from_user.id)
    ok, res = validate_amount(msg.text or "", MIN_WITHDRAW, user["balance"])
    if not ok:
        return await msg.answer(str(res))
    await state.update_data(amount=res)
    await state.set_state(WD.method)
    await msg.answer(f"💵 Сумма: <b>{fmt(res)}</b>\n\nВыбери метод:", reply_markup=methods_kb())


@router.callback_query(WD.method, F.data.startswith("wd:m:"))
async def wd_method(cb: CallbackQuery, state: FSMContext):
    method = cb.data.split(":")[2]
    if method not in ("card", "usdt", "crypto"):
        return await cb.answer()
    await state.update_data(method=method)
    await state.set_state(WD.wallet)
    label = {"card": "номер карты", "usdt": "адрес USDT TRC20", "crypto": "адрес кошелька"}[method]
    await cb.message.edit_text(f"📌 Метод: <b>{method}</b>\n\nВведи {label}:", reply_markup=cancel_kb())
    await cb.answer()


@router.message(WD.wallet)
async def wd_wallet(msg: Message, state: FSMContext):
    if (msg.text or "").startswith("/"):
        return
    data = await state.get_data()
    method = data["method"]
    ok, res = validate_wallet(method, msg.text or "")
    if not ok:
        return await msg.answer(str(res))
    await state.update_data(wallet=res)
    await state.set_state(WD.confirm)
    amount = data["amount"]
    await msg.answer(
        f"📋 <b>Проверь заявку:</b>\n━━━━━━━━━━━━━━━━━\n\n"
        f"💵 Сумма: <b>{fmt(amount)}</b>\n"
        f"📌 Метод: {method}\n"
        f"🔢 Реквизиты: <code>{esc(res)}</code>\n\nПодтверди:",
        reply_markup=confirm_kb()
    )


@router.callback_query(WD.confirm, F.data == "wd:confirm")
async def wd_confirm(cb: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    amount, method, wallet = data["amount"], data["method"], data["wallet"]
    user = await get_user(cb.from_user.id)
    if user["balance"] < amount:
        await state.clear()
        return await cb.answer("Недостаточно средств", show_alert=True)
    wid = await create_withdrawal(cb.from_user.id, amount, method, wallet)
    await state.clear()
    await cb.message.edit_text(
        f"✅ <b>Заявка создана</b>\n━━━━━━━━━━━━━━━━━\n\n"
        f"🆔 Заявка №{wid}\n"
        f"💵 Сумма: <b>{fmt(amount)}</b>\n"
        f"📌 Метод: {method}\n"
        f"🔢 Реквизиты: <code>{esc(wallet)}</code>\n"
        f"⏳ Статус: ожидает обработки",
        reply_markup=back_kb()
    )
    await cb.answer()
    admin_text = (
        f"💸 <b>Заявка на вывод №{wid}</b>\n━━━━━━━━━━━━━━━━━\n"
        f"👤 @{esc(cb.from_user.username or '—')} (ID: <code>{cb.from_user.id}</code>)\n"
        f"💵 Сумма: <b>{fmt(amount)}</b>\n"
        f"📌 Метод: {method}\n"
        f"🔢 Реквизиты: <code>{esc(wallet)}</code>"
    )
    await notify_admins_text(cb.bot, admin_text, admin_wd_kb(wid))


# ── TIKTOK ───────────────────────────────────────────────────
@router.callback_query(F.data == "menu:tiktok")
async def menu_tiktok(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    not_subbed = await check_subscriptions(cb.bot, cb.from_user.id)
    if not_subbed:
        return await cb.answer("📢 Сначала подпишись на каналы!", show_alert=True)
    text = (
        "🎬 <b>TikTok Задание</b>\n━━━━━━━━━━━━━━━━━\n\n"
        f"💰 Ставка: <b>{CPM:.2f}$</b> за 1000 просмотров\n"
        f"📊 Минимум: {MIN_VIEWS} просмотров\n"
        "🔥 Бонус: <b>+20%</b> за 100k+ просмотров\n"
        f"⚡ Лимит: {MAX_VIDEOS_PER_DAY} видео в сутки\n\n"
        "📌 <b>Требования:</b>\n"
        "1. Видео про Black Box\n"
        f"2. В описании: <b>{TIKTOK_CHANNEL}</b>\n"
        "3. Длина от 15 сек\n"
        "4. Скриншот статистики\n\n⚠️ Накрутка = бан"
    )
    await cb.message.edit_text(text, reply_markup=tiktok_menu_kb(), link_preview_options=NO_PREVIEW)
    await cb.answer()


@router.callback_query(F.data == "tk:rules")
async def tk_rules(cb: CallbackQuery):
    text = (
        f"📖 <b>Правила TikTok-заданий</b>\n━━━━━━━━━━━━━━━━━\n\n"
        f"1. Видео про Black Box\n"
        f"2. В описании: <b>{TIKTOK_CHANNEL}</b>\n"
        f"3. Длина от 15 сек\n"
        f"4. Один аккаунт = одно видео = одна заявка\n"
        f"5. Скриншот статистики\n"
        f"6. Проверка до 24ч\n\n"
        f"💡 <b>Бонусы:</b>\n"
        f"🔥 +20% за 100k+ (авто)\n"
        f"💎 +10% за качество (админ)\n\n🚫 Накрутка = бан"
    )
    await cb.message.edit_text(text, reply_markup=tiktok_menu_kb())
    await cb.answer()


@router.callback_query(F.data == "tk:send")
async def tk_send(cb: CallbackQuery, state: FSMContext):
    await state.set_state(TK.url)
    await cb.message.edit_text(
        "📤 <b>Шаг 1/2</b>\n\n"
        "Пришли ссылку на видео:\n"
        "<code>tiktok.com/@user/video/...</code>\n"
        "или <code>vm.tiktok.com/...</code>",
        reply_markup=cancel_kb()
    )
    await cb.answer()


@router.message(TK.url)
async def tk_url(msg: Message, state: FSMContext):
    if (msg.text or "").startswith("/"):
        return
    url = (msg.text or "").strip()
    if not is_tiktok_url(url):
        return await msg.answer("❌ Это не похоже на ссылку TikTok.")
    vid = parse_video_id(url)
    if await video_exists(vid):
        await state.clear()
        return await msg.answer("❌ Это видео уже отправляли.", reply_markup=back_kb())
    today = await count_tiktok_today(msg.from_user.id)
    if today >= MAX_VIDEOS_PER_DAY:
        await state.clear()
        return await msg.answer(f"❌ Лимит: {MAX_VIDEOS_PER_DAY} видео в сутки.", reply_markup=back_kb())
    await state.update_data(url=url, vid=vid)
    await state.set_state(TK.screenshot)
    await msg.answer("📸 <b>Шаг 2/2</b>\n\nПришли скриншот статистики (фото):", reply_markup=cancel_kb())


@router.message(TK.screenshot, F.photo)
async def tk_screenshot(msg: Message, state: FSMContext):
    data = await state.get_data()
    screenshot_id = msg.photo[-1].file_id
    tid = await create_tiktok(msg.from_user.id, data["url"], data["vid"], screenshot_id)
    sub = await get_tiktok(tid)
    await state.clear()
    await msg.answer(
        f"✅ <b>Заявка отправлена!</b>\n━━━━━━━━━━━━━━━━━\n"
        f"🆔 Заявка №{tid}\n"
        f"🔗 <a href=\"{esc(sub['video_url'])}\">Видео</a>\n"
        f"⏳ На проверке (до 24ч)\n\n"
        f"💰 Ставка: {CPM:.2f}$ за 1000 👀",
        reply_markup=back_kb(), link_preview_options=NO_PREVIEW
    )
    admin_caption = (
        f"🎬 <b>Новая TikTok заявка №{tid}</b>\n━━━━━━━━━━━━━━━━━\n"
        f"👤 @{esc(msg.from_user.username or '—')} (ID: <code>{msg.from_user.id}</code>)\n"
        f"🔗 <a href=\"{esc(sub['video_url'])}\">Видео</a>\n"
        f"📅 {sub['submitted_at'][:16].replace('T', ' ')}"
    )
    await notify_admins_photo(msg.bot, screenshot_id, admin_caption, admin_tk_initial_kb(tid))


@router.message(TK.screenshot)
async def tk_screenshot_wrong(msg: Message):
    if (msg.text or "").startswith("/"):
        return
    await msg.answer("❌ Нужно фото. Отправь скриншот как изображение.")


# ════════════════════════════════════════════════════════════
# АДМИН-ПАНЕЛЬ
# ════════════════════════════════════════════════════════════
@router.callback_query(F.data == "admin:menu")
async def admin_menu_back(cb: CallbackQuery, state: FSMContext):
    if not is_admin(cb.from_user.id):
        return await cb.answer("Нет доступа", show_alert=True)
    await state.clear()
    await cb.message.edit_text("⚙️ <b>Админ-панель</b>", reply_markup=admin_menu_kb())
    await cb.answer()


@router.callback_query(F.data == "admin:stats")
async def admin_stats(cb: CallbackQuery):
    if not is_admin(cb.from_user.id):
        return await cb.answer("Нет доступа", show_alert=True)
    s = await get_admin_stats()
    channels = await get_required_channels()
    text = (
        f"📊 <b>Статистика</b>\n━━━━━━━━━━━━━━━━━\n"
        f"👥 Юзеров: <b>{s['users']}</b> (забанено: {s['banned']})\n"
        f"💰 Балансы: {fmt(s['total_balance'])}\n"
        f"💸 Выплачено: {fmt(s['paid_out'])}\n"
        f"🎬 TikTok: {fmt(s['tiktok_paid'])}\n"
        f"🔗 Рефералы: {fmt(s['ref_paid'])}\n"
        f"⏳ Выводов: <b>{s['pending_wd']}</b>\n"
        f"⏳ TikTok: <b>{s['pending_tk']}</b>\n"
        f"📢 Каналов: <b>{len(channels)}</b>\n\n"
        f"⚙️ CPM: {CPM:.2f}$ · Мин.вывод: {fmt(MIN_WITHDRAW)} · Мин.просм.: {MIN_VIEWS}"
    )
    await cb.message.edit_text(text, reply_markup=kb([[btn("🔙 Назад", "admin:menu")]]))
    await cb.answer()


@router.callback_query(F.data == "admin:settings")
async def admin_settings(cb: CallbackQuery):
    if not is_admin(cb.from_user.id):
        return await cb.answer("Нет доступа", show_alert=True)
    text = (
        f"⚙️ <b>Настройки</b>\n━━━━━━━━━━━━━━━━━\n\n"
        f"💵 CPM: <b>{CPM:.2f}$</b>\n"
        f"📊 Мин. просмотров: <b>{MIN_VIEWS}</b>\n"
        f"📈 Макс. просмотров: <b>{MAX_VIEWS}</b>\n"
        f"⚡ Лимит видео/сутки: <b>{MAX_VIDEOS_PER_DAY}</b>\n"
        f"💸 Мин. вывод: <b>{fmt(MIN_WITHDRAW)}</b>\n"
        f"🔗 Бонус за реферала: <b>{fmt(REFERRAL_BONUS)}</b>\n"
        f"⏳ Мин. возраст реферера: <b>{REFERRER_MIN_AGE_MIN} мин</b>\n"
        f"⏱ Cooldown: <b>{WITHDRAWAL_COOLDOWN_HOURS} ч</b>\n\n"
        f"Изменить: <code>/set key value</code>\n"
        f"Например: <code>/set cpm 1.5</code>"
    )
    await cb.message.edit_text(text, reply_markup=kb([[btn("🔙 Назад", "admin:menu")]]))
    await cb.answer()


# ── КАНАЛЫ ───────────────────────────────────────────────────
@router.callback_query(F.data == "admin:channels")
async def admin_channels_list(cb: CallbackQuery, state: FSMContext):
    if not is_admin(cb.from_user.id):
        return await cb.answer("Нет доступа", show_alert=True)
    await state.clear()
    channels = await get_required_channels()
    if not channels:
        text = "📢 <b>Обязательные каналы</b>\n━━━━━━━━━━━━━━━━━\n\nСписок пуст."
    else:
        lines = ["📢 <b>Обязательные каналы</b>", "━━━━━━━━━━━━━━━━━", ""]
        for c in channels:
            lines.append(f"• #{c['id']} · <b>{esc(c['title'])}</b> · <code>{esc(c['chat_id'])}</code>")
        text = "\n".join(lines)
    rows = []
    for c in channels:
        rows.append([btn(f"🗑 Удалить #{c['id']} {c['title']}", f"adch:del:{c['id']}")])
    rows.append([btn("➕ Добавить канал", "adch:add")])
    rows.append([btn("🔙 Назад", "admin:menu")])
    await cb.message.edit_text(text, reply_markup=kb(rows))
    await cb.answer()


@router.callback_query(F.data == "adch:add")
async def adch_add_start(cb: CallbackQuery, state: FSMContext):
    if not is_admin(cb.from_user.id):
        return await cb.answer("Нет доступа", show_alert=True)
    await state.set_state(AdminChannel.waiting_id)
    await cb.message.edit_text(
        "➕ <b>Добавить канал</b>\n\n"
        "Шаг 1/3: Пришли ID канала или @username:\n"
        "Примеры: <code>-1001234567890</code> или <code>@my_channel</code>",
        reply_markup=cancel_kb()
    )
    await cb.answer()


@router.message(AdminChannel.waiting_id)
async def adch_waiting_id(msg: Message, state: FSMContext):
    if not is_admin(msg.from_user.id):
        return
    if (msg.text or "").startswith("/"):
        return
    chat_id = (msg.text or "").strip()
    if not (chat_id.startswith("@") or chat_id.lstrip("-").isdigit()):
        return await msg.answer("❌ Введи ID (число) или @username")
    await state.update_data(chat_id=chat_id)
    await state.set_state(AdminChannel.waiting_title)
    await msg.answer("✏️ Введи название канала (для отображения):")


@router.message(AdminChannel.waiting_title)
async def adch_waiting_title(msg: Message, state: FSMContext):
    if not is_admin(msg.from_user.id):
        return
    if (msg.text or "").startswith("/"):
        return
    title = (msg.text or "").strip()[:64]
    await state.update_data(title=title)
    await state.set_state(AdminChannel.waiting_link)
    await msg.answer(
        "🔗 Введи ссылку-приглашение (или «-» если публичный канал):"
    )


@router.message(AdminChannel.waiting_link)
async def adch_waiting_link(msg: Message, state: FSMContext):
    if not is_admin(msg.from_user.id):
        return
    if (msg.text or "").startswith("/"):
        return
    link = (msg.text or "").strip()
    if link == "-":
        link = None
    data = await state.get_data()
    cid = await add_required_channel(data["chat_id"], data["title"], link)
    await state.clear()
    await msg.answer(f"✅ Канал #{cid} добавлен!", reply_markup=admin_menu_kb())


@router.callback_query(F.data.startswith("adch:del:"))
async def adch_del(cb: CallbackQuery):
    if not is_admin(cb.from_user.id):
        return await cb.answer("Нет доступа", show_alert=True)
    cid = int(cb.data.split(":")[2])
    await remove_required_channel(cid)
    await cb.answer("✅ Удалён")
    await admin_channels_list(cb, None)


# ── ПОЛЬЗОВАТЕЛИ ─────────────────────────────────────────────
@router.callback_query(F.data == "admin:users")
async def admin_users_menu(cb: CallbackQuery, state: FSMContext):
    if not is_admin(cb.from_user.id):
        return await cb.answer("Нет доступа", show_alert=True)
    await state.clear()
    rows = [
        [btn("🔍 Найти пользователя", "adus:find")],
        [btn("💰 Изменить баланс", "adus:bal")],
        [btn("🚫 Забанить", "adus:ban"), btn("✅ Разбанить", "adus:unban")],
        [btn("🔙 Назад", "admin:menu")],
    ]
    await cb.message.edit_text("👥 <b>Управление пользователями</b>", reply_markup=kb(rows))
    await cb.answer()


@router.callback_query(F.data == "adus:find")
async def adus_find(cb: CallbackQuery, state: FSMContext):
    if not is_admin(cb.from_user.id):
        return await cb.answer("Нет доступа", show_alert=True)
    await state.set_state(AdminUser.waiting_query)
    await cb.message.edit_text("🔍 Введи ID или @username пользователя:", reply_markup=cancel_kb())
    await cb.answer()


@router.message(AdminUser.waiting_query)
async def adus_find_do(msg: Message, state: FSMContext):
    if not is_admin(msg.from_user.id):
        return
    if (msg.text or "").startswith("/"):
        return
    q = (msg.text or "").strip()
    user = None
    if q.isdigit():
        user = await get_user(int(q))
    else:
        user = await find_user_by_username(q)
    await state.clear()
    if not user:
        return await msg.answer("❌ Пользователь не найден", reply_markup=admin_menu_kb())
    tk = await get_user_tk_stats(user["user_id"])
    await msg.answer(
        f"👤 <b>Пользователь</b>\n━━━━━━━━━━━━━━━━━\n"
        f"🆔 ID: <code>{user['user_id']}</code>\n"
        f"📛 Имя: {esc(user['first_name'])}\n"
        f"👤 @{esc(user['username'] or '—')}\n"
        f"💰 Баланс: <b>{fmt(user['balance'])}</b>\n"
        f"📊 Заработано: {fmt(user['total_earned'])}\n"
        f"👥 Рефералов: <b>{user['referrals_count']}</b>\n"
        f"🎬 Видео: {user['tiktok_count']} (одобрено {tk['cnt']})\n"
        f"📈 Просмотры: {tk['views']:,}\n"
        f"🚫 Бан: {'<b>ДА</b>' if user['is_banned'] else 'нет'}",
        reply_markup=admin_menu_kb()
    )


@router.callback_query(F.data == "adus:bal")
async def adus_bal(cb: CallbackQuery, state: FSMContext):
    if not is_admin(cb.from_user.id):
        return await cb.answer("Нет доступа", show_alert=True)
    await state.set_state(AdminUser.waiting_amount)
    await cb.message.edit_text(
        "💰 Введи: <code>ID СУММА</code>\nНапример: <code>123456789 10.5</code>\n"
        "Сумма может быть отрицательной.",
        reply_markup=cancel_kb()
    )
    await cb.answer()


@router.message(AdminUser.waiting_amount)
async def adus_bal_do(msg: Message, state: FSMContext):
    if not is_admin(msg.from_user.id):
        return
    if (msg.text or "").startswith("/"):
        return
    parts = (msg.text or "").split()
    if len(parts) != 2 or not parts[0].isdigit():
        return await msg.answer("❌ Формат: ID СУММА")
    try:
        uid = int(parts[0])
        amt = float(parts[1].replace(",", "."))
    except ValueError:
        return await msg.answer("❌ Неверные числа")
    user = await get_user(uid)
    if not user:
        return await msg.answer("❌ Не найден")
    await add_balance(uid, amt, "admin_adjust", {"admin": msg.from_user.id})
    await state.clear()
    await msg.answer(f"✅ Баланс {uid} изменён на <b>{amt:+.2f}$</b>", reply_markup=admin_menu_kb())


@router.callback_query(F.data == "adus:ban")
async def adus_ban(cb: CallbackQuery, state: FSMContext):
    if not is_admin(cb.from_user.id):
        return await cb.answer("Нет доступа", show_alert=True)
    await state.set_state(AdminUser.waiting_ban_id)
    await cb.message.edit_text("🚫 Введи ID пользователя для бана:", reply_markup=cancel_kb())
    await cb.answer()


@router.message(AdminUser.waiting_ban_id)
async def adus_ban_do(msg: Message, state: FSMContext):
    if not is_admin(msg.from_user.id):
        return
    if (msg.text or "").startswith("/"):
        return
    if not (msg.text or "").strip().isdigit():
        return await msg.answer("❌ Введи числовой ID")
    uid = int(msg.text.strip())
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("UPDATE users SET is_banned=1 WHERE user_id=?", (uid,))
        await db.execute("DELETE FROM captcha_pending WHERE user_id=?", (uid,))
        await db.commit()
    await state.clear()
    await msg.answer(f"✅ {uid} забанен", reply_markup=admin_menu_kb())
    try:
        await msg.bot.send_message(uid, "🚫 <b>Твой аккаунт забанен</b>")
    except Exception:
        pass


@router.callback_query(F.data == "adus:unban")
async def adus_unban(cb: CallbackQuery, state: FSMContext):
    if not is_admin(cb.from_user.id):
        return await cb.answer("Нет доступа", show_alert=True)
    await state.set_state(AdminUser.waiting_unban_id)
    await cb.message.edit_text("✅ Введи ID пользователя для разбана:", reply_markup=cancel_kb())
    await cb.answer()


@router.message(AdminUser.waiting_unban_id)
async def adus_unban_do(msg: Message, state: FSMContext):
    if not is_admin(msg.from_user.id):
        return
    if (msg.text or "").startswith("/"):
        return
    if not (msg.text or "").strip().isdigit():
        return await msg.answer("❌ Введи числовой ID")
    uid = int(msg.text.strip())
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("UPDATE users SET is_banned=0 WHERE user_id=?", (uid,))
        await db.commit()
    await state.clear()
    await msg.answer(f"✅ {uid} разбанен", reply_markup=admin_menu_kb())


# ── ВЫВОДЫ ───────────────────────────────────────────────────
@router.callback_query(F.data == "admin:wd")
async def admin_wd_list(cb: CallbackQuery):
    if not is_admin(cb.from_user.id):
        return await cb.answer("Нет доступа", show_alert=True)
    items = await get_pending_withdrawals(20)
    if not items:
        return await cb.message.edit_text("✅ Нет заявок на вывод.", reply_markup=kb([[btn("🔙 Назад", "admin:menu")]]))
    lines = ["💸 <b>Заявки на вывод</b>", "━━━━━━━━━━━━━━━━━", ""]
    rows = []
    for i in items:
        lines.append(f"№{i['id']} · {fmt(i['amount'])} · {i['method']} · id{i['user_id']}")
        rows.append([btn(f"✅ №{i['id']}", f"adwd:ok:{i['id']}"), btn("❌", f"adwd:no:{i['id']}")])
    rows.append([btn("🔙 Назад", "admin:menu")])
    await cb.message.edit_text("\n".join(lines), reply_markup=kb(rows))
    await cb.answer()


@router.callback_query(F.data.startswith("adwd:ok:"))
async def admin_wd_ok(cb: CallbackQuery):
    if not is_admin(cb.from_user.id):
        return await cb.answer("Нет доступа", show_alert=True)
    wid = int(cb.data.split(":")[2])
    wd = await get_withdrawal(wid)
    if not wd or wd["status"] != "pending":
        return await cb.answer("Уже обработана", show_alert=True)
    await set_wd_status(wid, "approved")
    await log_tx(wd["user_id"], "withdrawal", -wd["amount"], {"wid": wid})
    await cb.message.edit_text((cb.message.text or "") + "\n\n✅ <b>ОДОБРЕНО</b>")
    await cb.answer("Одобрено")
    try:
        await cb.bot.send_message(
            wd["user_id"],
            f"✅ <b>Вывод одобрен!</b>\n💵 {fmt(wd['amount'])}\n📌 {wd['method']}\n🔢 <code>{esc(wd['wallet'])}</code>"
        )
    except Exception:
        pass


@router.callback_query(F.data.startswith("adwd:no:"))
async def admin_wd_no(cb: CallbackQuery, state: FSMContext):
    if not is_admin(cb.from_user.id):
        return await cb.answer("Нет доступа", show_alert=True)
    wid = int(cb.data.split(":")[2])
    wd = await get_withdrawal(wid)
    if not wd or wd["status"] != "pending":
        return await cb.answer("Уже обработана", show_alert=True)
    await state.update_data(wd_id=wid)
    await state.set_state(AdminWD.reject_reason)
    await cb.message.answer(f"✏️ Причина отклонения заявки №{wid} (или «-»):")
    await cb.answer()


@router.message(AdminWD.reject_reason)
async def admin_wd_reject_reason(msg: Message, state: FSMContext):
    if not is_admin(msg.from_user.id):
        return
    if (msg.text or "").startswith("/"):
        return
    data = await state.get_data()
    wid = data.get("wd_id")
    await state.clear()
    if not wid:
        return await msg.answer("Ошибка: заявка не найдена")
    reason = (msg.text or "-").strip() or "-"
    wd = await get_withdrawal(wid)
    if not wd or wd["status"] != "pending":
        return await msg.answer("Заявка уже обработана")
    await set_wd_status(wid, "rejected", reason)
    await refund_balance(wd["user_id"], wd["amount"], {"wid": wid, "reason": reason})
    await msg.answer(f"❌ Заявка №{wid} отклонена. Баланс возвращён.")
    try:
        await msg.bot.send_message(
            wd["user_id"],
            f"❌ <b>Вывод отклонён</b>\n🆔 №{wid}\n📌 Причина: {esc(reason)}\n\n💰 {fmt(wd['amount'])} возвращены на баланс."
        )
    except Exception:
        pass


# ── TIKTOK ЗАЯВКИ ───────────────────────────────────────────
@router.callback_query(F.data == "admin:tk")
async def admin_tk_list(cb: CallbackQuery):
    if not is_admin(cb.from_user.id):
        return await cb.answer("Нет доступа", show_alert=True)
    items = await get_pending_tiktoks(20)
    if not items:
        return await cb.message.edit_text("✅ Нет TikTok заявок.", reply_markup=kb([[btn("🔙 Назад", "admin:menu")]]))
    lines = ["🎬 <b>TikTok заявки</b>", "━━━━━━━━━━━━━━━━━", ""]
    rows = []
    for i in items:
        lines.append(f"№{i['id']} · id{i['user_id']}")
        rows.append([btn(f"№{i['id']}", f"adtk:view:{i['id']}")])
    rows.append([btn("🔙 Назад", "admin:menu")])
    await cb.message.edit_text("\n".join(lines), reply_markup=kb(rows))
    await cb.answer()


@router.callback_query(F.data.startswith("adtk:view:"))
async def admin_tk_view(cb: CallbackQuery):
    if not is_admin(cb.from_user.id):
        return await cb.answer("Нет доступа", show_alert=True)
    tid = int(cb.data.split(":")[2])
    sub = await get_tiktok(tid)
    if not sub:
        return await cb.answer("Не найдено", show_alert=True)
    if sub["status"] != "pending":
        return await cb.answer(f"Статус: {sub['status']}", show_alert=True)
    if sub["screenshot_id"]:
        try:
            await cb.message.answer_photo(
                sub["screenshot_id"],
                caption=f"🎬 Заявка №{tid}\n👤 id{sub['user_id']}\n🔗 <a href=\"{esc(sub['video_url'])}\">Видео</a>",
                reply_markup=admin_tk_initial_kb(tid),
            )
            return await cb.answer()
        except Exception:
            pass
    await cb.message.answer(
        f"🎬 Заявка №{tid}\n🔗 <a href=\"{esc(sub['video_url'])}\">Видео</a>\n\nПросмотры ещё не введены.",
        reply_markup=admin_tk_initial_kb(tid),
        link_preview_options=NO_PREVIEW
    )
    await cb.answer()


@router.callback_query(F.data.startswith("adtk:views:"))
async def admin_tk_views(cb: CallbackQuery, state: FSMContext):
    if not is_admin(cb.from_user.id):
        return await cb.answer("Нет доступа", show_alert=True)
    tid = int(cb.data.split(":")[2])
    sub = await get_tiktok(tid)
    if not sub or sub["status"] != "pending":
        return await cb.answer("Уже обработана", show_alert=True)
    await state.update_data(tid=tid)
    await state.set_state(AdminTK.views)
    await cb.message.answer(f"✏️ Введи количество просмотров для №{tid}:\nДиапазон: {MIN_VIEWS} – {MAX_VIEWS:,}")
    await cb.answer()


@router.message(AdminTK.views)
async def admin_tk_views_process(msg: Message, state: FSMContext):
    if not is_admin(msg.from_user.id):
        return
    if (msg.text or "").startswith("/"):
        return
    try:
        views = int((msg.text or "").strip().replace(" ", "").replace(",", ""))
    except ValueError:
        return await msg.answer("❌ Введи целое число")
    if views < MIN_VIEWS:
        return await msg.answer(f"❌ Минимум {MIN_VIEWS}")
    if views > MAX_VIEWS:
        return await msg.answer(f"❌ Максимум {MAX_VIEWS}")
    data = await state.get_data()
    tid = data.get("tid")
    await state.clear()
    if not tid:
        return await msg.answer("Ошибка: заявка не найдена")
    sub = await get_tiktok(tid)
    if not sub or sub["status"] != "pending":
        return await msg.answer("Заявка уже обработана")
    await update_tiktok(tid, views_count=views)
    sub = await get_tiktok(tid)
    calc = calc_payout(views, sub["bonus_viral"], sub["bonus_quality"])
    await msg.answer(_tk_preview_text(sub, calc), reply_markup=admin_tk_preview_kb(tid, sub))


@router.callback_query(F.data.startswith("adtk:viral:"))
async def admin_tk_viral(cb: CallbackQuery):
    if not is_admin(cb.from_user.id):
        return await cb.answer("Нет доступа", show_alert=True)
    tid = int(cb.data.split(":")[2])
    sub = await get_tiktok(tid)
    if not sub or sub["status"] != "pending" or sub["views_count"] == 0:
        return await cb.answer("Сначала введи просмотры", show_alert=True)
    new_val = 0 if sub["bonus_viral"] else 1
    await update_tiktok(tid, bonus_viral=new_val)
    sub = await get_tiktok(tid)
    calc = calc_payout(sub["views_count"], sub["bonus_viral"], sub["bonus_quality"])
    await cb.message.edit_text(_tk_preview_text(sub, calc), reply_markup=admin_tk_preview_kb(tid, sub))
    await cb.answer()


@router.callback_query(F.data.startswith("adtk:quality:"))
async def admin_tk_quality(cb: CallbackQuery):
    if not is_admin(cb.from_user.id):
        return await cb.answer("Нет доступа", show_alert=True)
    tid = int(cb.data.split(":")[2])
    sub = await get_tiktok(tid)
    if not sub or sub["status"] != "pending" or sub["views_count"] == 0:
        return await cb.answer("Сначала введи просмотры", show_alert=True)
    new_val = 0 if sub["bonus_quality"] else 1
    await update_tiktok(tid, bonus_quality=new_val)
    sub = await get_tiktok(tid)
    calc = calc_payout(sub["views_count"], sub["bonus_viral"], sub["bonus_quality"])
    await cb.message.edit_text(_tk_preview_text(sub, calc), reply_markup=admin_tk_preview_kb(tid, sub))
    await cb.answer()


@router.callback_query(F.data.startswith("adtk:ok:"))
async def admin_tk_confirm(cb: CallbackQuery):
    if not is_admin(cb.from_user.id):
        return await cb.answer("Нет доступа", show_alert=True)
    tid = int(cb.data.split(":")[2])
    sub = await get_tiktok(tid)
    if not sub or sub["status"] != "pending":
        return await cb.answer("Уже обработана", show_alert=True)
    if sub["views_count"] < MIN_VIEWS:
        return await cb.answer("Сначала введи просмотры", show_alert=True)
    calc = calc_payout(sub["views_count"], sub["bonus_viral"], sub["bonus_quality"])
    final = calc["final"]
    await update_tiktok(tid, status="approved", final_payout=final, verified_at=now_iso())
    await add_balance(sub["user_id"], final, "tiktok", {"tid": tid, "views": sub["views_count"], "bp": calc["bp"]})
    text = (
        f"✅ <b>Заявка №{tid} одобрена</b>\n━━━━━━━━━━━━━━━━━\n"
        f"📊 Просмотры: {sub['views_count']:,}\n💵 База: {calc['base']:.2f}$\n"
        + (f"🔥 Бонус: +{calc['bonus']:.2f}$ ({calc['bp']}%)\n" if calc['bp'] else "")
        + f"━━━━━━━━━━━━━━━━━\n💸 <b>Начислено: {final:.2f}$</b>"
    )
    await cb.message.edit_text(text)
    await cb.answer("✅ Начислено")
    try:
        await cb.bot.send_message(
            sub["user_id"],
            f"✅ <b>Видео одобрено!</b>\n━━━━━━━━━━━━━━━━━\n🆔 Заявка №{tid}\n"
            f"📊 Просмотры: {sub['views_count']:,}\n💵 База: {calc['base']:.2f}$\n"
            + (f"🔥 Бонус: +{calc['bonus']:.2f}$ ({calc['bp']}%)\n" if calc['bp'] else "")
            + f"━━━━━━━━━━━━━━━━━\n💰 Начислено: <b>{final:.2f}$</b>"
        )
    except Exception:
        pass


@router.callback_query(F.data.startswith("adtk:no:"))
async def admin_tk_reject(cb: CallbackQuery, state: FSMContext):
    if not is_admin(cb.from_user.id):
        return await cb.answer("Нет доступа", show_alert=True)
    tid = int(cb.data.split(":")[2])
    sub = await get_tiktok(tid)
    if not sub or sub["status"] != "pending":
        return await cb.answer("Уже обработана", show_alert=True)
    await state.update_data(tid=tid)
    await state.set_state(AdminTK.reject_reason)
    await cb.message.answer(f"✏️ Причина отклонения заявки №{tid} (или «-»):")
    await cb.answer()


@router.message(AdminTK.reject_reason)
async def admin_tk_reject_reason(msg: Message, state: FSMContext):
    if not is_admin(msg.from_user.id):
        return
    if (msg.text or "").startswith("/"):
        return
    data = await state.get_data()
    tid = data.get("tid")
    await state.clear()
    if not tid:
        return await msg.answer("Ошибка: заявка не найдена")
    reason = (msg.text or "-").strip() or "-"
    sub = await get_tiktok(tid)
    if not sub or sub["status"] != "pending":
        return await msg.answer("Заявка уже обработана")
    await update_tiktok(tid, status="rejected", admin_comment=reason, verified_at=now_iso())
    await msg.answer(f"❌ Заявка №{tid} отклонена.")
    try:
        await msg.bot.send_message(
            sub["user_id"],
            f"❌ <b>Видео отклонено</b>\n🆔 Заявка №{tid}\n📌 Причина: {esc(reason)}"
        )
    except Exception:
        pass


# ── РАССЫЛКА ─────────────────────────────────────────────────
@router.callback_query(F.data == "admin:broadcast")
async def admin_bc_start(cb: CallbackQuery, state: FSMContext):
    if not is_admin(cb.from_user.id):
        return await cb.answer("Нет доступа", show_alert=True)
    await state.set_state(AdminBroadcast.waiting)
    await cb.message.edit_text(
        "📢 <b>Рассылка</b>\n\nОтправь сообщение (текст или фото с подписью):",
        reply_markup=kb([[btn("❌ Отмена", "admin:menu")]])
    )
    await cb.answer()


@router.message(AdminBroadcast.waiting)
async def admin_bc_send(msg: Message, state: FSMContext):
    if not is_admin(msg.from_user.id):
        return
    if (msg.text or "").startswith("/"):
        return
    await state.clear()
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute("SELECT user_id FROM users WHERE is_banned=0") as cur:
            users = [r[0] for r in await cur.fetchall()]
    if not users:
        return await msg.answer("❌ Нет пользователей.")
    status_msg = await msg.answer(f"📢 Отправляю... 0/{len(users)}")
    success = fail = 0
    for i, uid in enumerate(users):
        try:
            if msg.photo:
                await msg.bot.send_photo(uid, msg.photo[-1].file_id, caption=msg.caption or "")
            elif msg.text:
                await msg.bot.send_message(uid, msg.text)
            else:
                fail += 1
                continue
            success += 1
        except Exception:
            fail += 1
        if (i + 1) % 20 == 0:
            try:
                await status_msg.edit_text(f"📢 Отправляю... {i+1}/{len(users)}")
            except Exception:
                pass
    try:
        await status_msg.edit_text(f"✅ <b>Рассылка завершена</b>\n📤 Отправлено: <b>{success}</b>\n❌ Ошибок: {fail}")
    except Exception:
        pass
    await msg.answer("⚙️ <b>Админ-панель</b>", reply_markup=admin_menu_kb())


@router.callback_query(F.data == "admin:help")
async def admin_help(cb: CallbackQuery):
    if not is_admin(cb.from_user.id):
        return await cb.answer("Нет доступа", show_alert=True)
    text = (
        "ℹ️ <b>Помощь по админке</b>\n━━━━━━━━━━━━━━━━━\n\n"
        "⚙️ <b>Команды:</b>\n"
        "/admin — эта панель\n"
        "/settings — все настройки\n"
        "/set key value — изменить настройку\n\n"
        "🔑 <b>Ключи /set:</b>\n"
        "• <code>cpm</code> — $ за 1000 просмотров\n"
        "• <code>min_views</code> — мин. просмотры\n"
        "• <code>max_views</code> — макс. просмотры\n"
        "• <code>max_videos_per_day</code> — лимит/сутки\n"
        "• <code>min_withdraw</code> — мин. вывод\n"
        "• <code>referral_bonus</code> — бонус за реф.\n"
        "• <code>referrer_min_age_min</code> — мин. возраст реферера\n"
        "• <code>withdrawal_cooldown_hours</code> — кулдаун вывода\n\n"
        "Пример: <code>/set cpm 2.0</code>"
    )
    await cb.message.edit_text(text, reply_markup=kb([[btn("🔙 Назад", "admin:menu")]]))
    await cb.answer()


# ════════════════════════════════════════════════════════════
# HTTP-СЕРВЕР ДЛЯ RENDER
# ════════════════════════════════════════════════════════════
async def start_web_server():
    app = web.Application()

    async def health(request):
        return web.Response(text="Traffic Black Box is running")

    app.router.add_get("/", health)
    app.router.add_get("/health", health)
    runner = web.AppRunner(app)
    await runner.setup()
    port = int(os.getenv("PORT", "8080"))
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()


# ════════════════════════════════════════════════════════════
# ЗАПУСК
# ════════════════════════════════════════════════════════════
async def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s")
    if not BOT_TOKEN:
        raise SystemExit("❌ BOT_TOKEN не указан")

    await init_db()
    await reload_settings()

    bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode="HTML"))
    dp = Dispatcher(storage=MemoryStorage())
    dp.include_router(router)

    try:
        await bot.delete_webhook(drop_pending_updates=True)
    except Exception:
        pass

    try:
        await bot.set_my_commands([
            BotCommand(command="start", description="Главное меню"),
            BotCommand(command="cancel", description="Отменить действие"),
            BotCommand(command="admin", description="Админ-панель"),
        ])
    except Exception:
        pass

    await start_web_server()
    print("✅ Traffic Black Box v3 запущен на Render")
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
