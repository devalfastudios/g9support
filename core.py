"""Спільне ядро: налаштування, база даних у пам'яті, звернення, картки для адміна."""
import asyncio
import html
import json
import logging
import os
import re
import time
from pathlib import Path

from dotenv import load_dotenv

from aiogram import Bot
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from store import make_store

load_dotenv()

BOT_TOKEN = os.environ["BOT_TOKEN"]
ADMIN_CHAT_ID = int(os.environ["ADMIN_CHAT_ID"])

# Хто вважається адміном у міні-застосунку (ID користувачів через кому).
# Якщо ADMIN_CHAT_ID — це особистий чат (додатній ID), він додається автоматично.
ADMIN_IDS: set[int] = {int(x) for x in os.getenv("ADMIN_USER_IDS", "").replace(" ", "").split(",") if x}
if ADMIN_CHAT_ID > 0:
    ADMIN_IDS.add(ADMIN_CHAT_ID)

# True — можна додавати скріншоти; False — тільки текст (бот і міні-застосунок).
ALLOW_MEDIA = True

MAX_DESCRIPTION = 3000
MAX_REPLY = 3500
MAX_MEDIA = 5
MAX_TICKETS_STORED = 1000
TICKETS_PER_HOUR = 5

BASE_DIR = Path(__file__).resolve().parent

STATUS_LABELS = {"new": "Нове", "in_progress": "В роботі", "done": "Вирішено"}
DEFAULT_TEMPLATES = [
    "Дякуємо за звернення! Вже розбираємось.",
    "Спробуйте оновити лаунчер до останньої версії та повторити.",
    "Надішліть, будь ласка, скріншот або відео проблеми.",
    "Дякуємо за ідею! Додали її до списку планів.",
]

STORE = make_store(BASE_DIR)
_lock = asyncio.Lock()

DB: dict = {"started": [], "blocked": [], "next_ticket": 1, "tickets": {}, "templates": list(DEFAULT_TEMPLATES)}
STARTED: set[int] = set()
BLOCKED: set[int] = set()
TICKETS: dict[str, dict] = DB["tickets"]


def _as_dict(value) -> dict:
    """Firebase може повернути словник із числовими ключами як список — нормалізуємо."""
    if isinstance(value, list):
        return {str(i): v for i, v in enumerate(value) if v}
    return dict(value or {})


async def init_db() -> None:
    data = await STORE.load()

    # Одноразовий імпорт зі старих файлів попередньої версії бота
    for name, key in (("started_users.json", "started"), ("blocked_users.json", "blocked")):
        if key not in data:
            try:
                data[key] = json.loads((BASE_DIR / name).read_text(encoding="utf-8"))
            except (OSError, ValueError):
                pass

    DB["started"] = [int(x) for x in (data.get("started") or []) if x]
    DB["blocked"] = [int(x) for x in (data.get("blocked") or []) if x]
    DB["next_ticket"] = int(data.get("next_ticket") or 1)
    DB["templates"] = [t for t in (data.get("templates") or DEFAULT_TEMPLATES) if t]
    DB["tickets"].clear()
    DB["tickets"].update(_as_dict(data.get("tickets")))
    for t in DB["tickets"].values():
        t["votes"] = [int(v) for v in (t.get("votes") or [])]
        t["messages"] = list(t.get("messages") or [])
        t["media"] = list(t.get("media") or [])

    STARTED.clear(); STARTED.update(DB["started"])
    BLOCKED.clear(); BLOCKED.update(DB["blocked"])


async def persist(*keys: str) -> None:
    async with _lock:
        DB["started"] = sorted(STARTED)
        DB["blocked"] = sorted(BLOCKED)
        while len(DB["tickets"]) > MAX_TICKETS_STORED:
            DB["tickets"].pop(next(iter(DB["tickets"])))
        await STORE.save(DB, keys or tuple(DB.keys()))


# ---------------------------------------------------------------- ліміт звернень

_recent: dict[int, list[float]] = {}


def rate_limited(user_id: int) -> bool:
    now = time.time()
    hist = [t for t in _recent.get(user_id, []) if now - t < 3600]
    _recent[user_id] = hist
    if len(hist) >= TICKETS_PER_HOUR:
        return True
    hist.append(now)
    return False


# ---------------------------------------------------------------- звернення

async def create_ticket(user_id: int, name: str, username: str | None, category: str,
                        text: str, media: list[dict]) -> dict:
    tid = DB["next_ticket"]
    DB["next_ticket"] = tid + 1
    now = int(time.time())
    ticket = {
        "id": tid, "user_id": user_id, "name": name, "username": username or "",
        "category": category, "text": text, "status": "new",
        "created": now, "updated": now, "messages": [], "media": media,
        "public": False, "votes": [],
    }
    DB["tickets"][str(tid)] = ticket
    await persist("tickets", "next_ticket")
    return ticket


def topic_of(ticket: dict) -> str:
    topic = re.sub(r"\s+", " ", ticket.get("text", "")).strip()
    return topic[:60] + ("…" if len(topic) > 60 else "")


def card_text(ticket: dict) -> str:
    username = f"@{html.escape(ticket['username'])}" if ticket.get("username") else "немає username"
    return (
        f"<b>G9 Support — {html.escape(ticket['category'])} #{ticket['id']}</b>\n"
        f"Статус: <b>{STATUS_LABELS.get(ticket['status'], ticket['status'])}</b>\n"
        f"Від: {html.escape(ticket['name'])} ({username}, ID: <code>{ticket['user_id']}</code>)\n\n"
        f"<b>Опис:</b>\n{html.escape(ticket['text'])}"
    )


def card_kb(ticket: dict) -> InlineKeyboardMarkup:
    tid, uid = ticket["id"], ticket["user_id"]
    if uid in BLOCKED:
        block = InlineKeyboardButton(text="Розблокувати", callback_data=f"unblock:{uid}:{tid}")
    else:
        block = InlineKeyboardButton(text="Заблокувати", callback_data=f"block:{uid}:{tid}")
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=f"Відповісти на #{tid}", callback_data=f"reply:{tid}")],
        [
            InlineKeyboardButton(text="В роботі", callback_data=f"st:{tid}:in_progress"),
            InlineKeyboardButton(text="Вирішено", callback_data=f"st:{tid}:done"),
        ],
        [block],
    ])


async def send_card(bot: Bot, ticket: dict, send_media: bool = True) -> None:
    """Вкладення йдуть першими, картка з кнопками — останньою (кнопки внизу)."""
    if send_media:
        for m in ticket["media"]:
            if m["kind"] == "photo":
                await bot.send_photo(ADMIN_CHAT_ID, m["file_id"])
            elif m["kind"] == "video":
                await bot.send_video(ADMIN_CHAT_ID, m["file_id"])
    await bot.send_message(ADMIN_CHAT_ID, card_text(ticket), parse_mode="HTML", reply_markup=card_kb(ticket))


async def set_status(bot: Bot, ticket: dict, status: str, notify: bool = True) -> None:
    if status not in STATUS_LABELS or ticket["status"] == status:
        return
    ticket["status"] = status
    ticket["updated"] = int(time.time())
    await persist("tickets")
    if notify:
        try:
            await bot.send_message(
                ticket["user_id"],
                f"Статус вашого звернення #{ticket['id']} змінено: <b>{STATUS_LABELS[status]}</b>",
                parse_mode="HTML",
            )
        except Exception:
            pass


async def admin_reply(bot: Bot, ticket: dict, text: str) -> None:
    """Надсилає відповідь користувачу, записує її в історію звернення. Кидає виняток при помилці."""
    await bot.send_message(
        ticket["user_id"],
        f"<b>Відповідь підтримки</b>\n"
        f"На ваше звернення #{ticket['id']} ({html.escape(ticket['category'])}: "
        f"<i>{html.escape(topic_of(ticket))}</i>):\n\n{html.escape(text)}",
        parse_mode="HTML",
    )
    ticket["messages"].append({"from": "admin", "text": text, "ts": int(time.time())})
    ticket["updated"] = int(time.time())
    if ticket["status"] == "new":
        ticket["status"] = "in_progress"
    await persist("tickets")


async def block_user(bot: Bot, uid: int, blocked: bool, notify: bool = True) -> None:
    if blocked:
        if uid in ADMIN_IDS or uid == ADMIN_CHAT_ID:
            return
        BLOCKED.add(uid)
    else:
        BLOCKED.discard(uid)
    await persist("blocked")
    if notify:
        try:
            await bot.send_message(
                uid,
                "Вас заблоковано за порушення правил. Доступ до бота обмежено." if blocked
                else "Доступ до бота відновлено.",
            )
        except Exception:
            pass
