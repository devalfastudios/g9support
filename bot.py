import asyncio
import hashlib
import html
import logging
import os
import re
from pathlib import Path

from aiohttp import web

from aiogram import Bot, Dispatcher, F
from aiogram.filters import BaseFilter, Command, CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    MenuButtonWebApp,
    Message,
    ReplyKeyboardMarkup,
    User,
    WebAppInfo,
)

import core
from core import (
    ADMIN_CHAT_ID, ALLOW_MEDIA, BLOCKED, BOT_TOKEN, MAX_DESCRIPTION, MAX_MEDIA, MAX_REPLY,
    STARTED, STATUS_LABELS, TICKETS, admin_reply, block_user, card_kb, card_text, create_ticket,
    init_db, persist, rate_limited, send_card, set_status, topic_of,
)
from api import auth_middleware, setup_routes

logging.basicConfig(level=logging.INFO)

# Адреса міні-застосунку. На Render підставляється автоматично (RENDER_EXTERNAL_URL).
PUBLIC_URL = (os.getenv("PUBLIC_URL") or os.getenv("RENDER_EXTERNAL_URL") or "").rstrip("/")
WEBAPP_URL = f"{PUBLIC_URL}/app" if PUBLIC_URL else ""
PORT = int(os.getenv("PORT", "8080"))
WEBAPP_DIR = Path(__file__).resolve().parent / "webapp"


# ---------------------------------------------------------------- фільтри

class NotStarted(BaseFilter):
    """Користувач ще жодного разу не натискав /start."""

    async def __call__(self, message: Message) -> bool:
        return bool(message.from_user) and message.from_user.id not in STARTED


class IsBlocked(BaseFilter):
    """Користувач заблокований адміністратором (адміністратора заблокувати не можна)."""

    async def __call__(self, event: Message | CallbackQuery) -> bool:
        user = event.from_user
        if not user or user.id not in BLOCKED:
            return False
        chat = event.chat if isinstance(event, Message) else (event.message.chat if event.message else None)
        return not (chat and chat.id == ADMIN_CHAT_ID)


# ---------------------------------------------------------------- форми та клавіатури

class TicketForm(StatesGroup):
    waiting_description = State()
    waiting_media = State()


class AdminReply(StatesGroup):
    waiting_text = State()


def main_menu_kb() -> ReplyKeyboardMarkup:
    rows = []
    if WEBAPP_URL:
        rows.append([KeyboardButton(text="Відкрити застосунок", web_app=WebAppInfo(url=WEBAPP_URL))])
    rows.append([KeyboardButton(text="Повідомити про проблему")])
    rows.append([KeyboardButton(text="Запропонувати ідею")])
    return ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True)


def media_step_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="Готово, надіслати", callback_data="send_now")],
            [InlineKeyboardButton(text="Скасувати", callback_data="cancel")],
        ]
    )


def cancel_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="Скасувати", callback_data="cancel")]]
    )


def cancel_reply_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="Скасувати відповідь", callback_data="cancel_reply")]]
    )


def extract_user_id_from_admin_text(text: str | None) -> int | None:
    if not text:
        return None
    match = re.search(r"ID:\s*(\d+)", text)
    return int(match.group(1)) if match else None


def is_admin_callback(callback: CallbackQuery) -> bool:
    return bool(callback.message) and callback.message.chat.id == ADMIN_CHAT_ID


async def refresh_card(callback: CallbackQuery, ticket: dict) -> None:
    try:
        await callback.message.edit_text(card_text(ticket), parse_mode="HTML", reply_markup=card_kb(ticket))
    except Exception:
        pass  # «message is not modified» та подібне — не страшно


dp = Dispatcher(storage=MemoryStorage())

PRIVATE = F.chat.type == "private"
NOT_ADMIN = F.chat.id != ADMIN_CHAT_ID
ADMIN = F.chat.id == ADMIN_CHAT_ID


# ---------------------------------------------------------------- заблоковані (найвищий пріоритет)

@dp.message(IsBlocked())
async def blocked_message(message: Message) -> None:
    return  # мовчимо


@dp.callback_query(IsBlocked())
async def blocked_callback(callback: CallbackQuery) -> None:
    await callback.answer()


# ---------------------------------------------------------------- /start та шлюз

@dp.message(PRIVATE, CommandStart())
async def cmd_start(message: Message, state: FSMContext) -> None:
    await state.clear()
    if message.from_user.id not in STARTED:
        STARTED.add(message.from_user.id)
        await persist("started")
    await message.answer(
        "Привіт! Це підтримка <b>G9 Support</b>.\n"
        "Оберіть розділ нижче:",
        parse_mode="HTML",
        reply_markup=main_menu_kb(),
    )


@dp.message(PRIVATE, NOT_ADMIN, NotStarted())
async def must_press_start(message: Message) -> None:
    await message.answer(
        "Щоб користуватися ботом, спочатку натисніть /start.",
        reply_markup=ReplyKeyboardMarkup(
            keyboard=[[KeyboardButton(text="/start")]],
            resize_keyboard=True,
            one_time_keyboard=True,
        ),
    )


@dp.message(PRIVATE, Command("cancel"))
async def cmd_cancel(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer("Дію скасовано. Оберіть розділ:", reply_markup=main_menu_kb())


# ---------------------------------------------------------------- заборонений контент

async def _safe_delete(message: Message) -> None:
    try:
        await message.delete()
    except Exception:
        pass


# Голосові, кружечки, стікери, GIF — заборонені ВСЮДИ і для всіх (також для адміністратора).
@dp.message(PRIVATE, F.voice | F.video_note | F.sticker | F.animation)
async def reject_forbidden(message: Message, state: FSMContext) -> None:
    if message.voice:
        what = "Голосові повідомлення"
    elif message.video_note:
        what = "Відеокружечки"
    elif message.sticker:
        what = "Стікери"
    else:
        what = "GIF-анімації"

    in_media_step = await state.get_state() == TicketForm.waiting_media
    await _safe_delete(message)
    await message.answer(
        f"{what} заборонені. Надсилайте лише текст" + (", фото або відео." if in_media_step else "."),
        reply_markup=media_step_kb() if in_media_step else None,
    )


# Усе, що не текст, дозволено ТІЛЬКИ на кроці «вкладення». Всюди інде — відхиляється й видаляється.
@dp.message(PRIVATE, ~F.text, ~F.web_app_data, ~StateFilter(TicketForm.waiting_media))
async def reject_non_text(message: Message) -> None:
    await _safe_delete(message)
    await message.answer("Надсилайте лише текст. Фото, відео та файли тут заборонені.")


# ---------------------------------------------------------------- дії адміністратора

@dp.callback_query(F.data.startswith("reply:"))
async def admin_press_reply(callback: CallbackQuery, state: FSMContext) -> None:
    if not is_admin_callback(callback):
        await callback.answer()
        return
    ticket = TICKETS.get(callback.data.split(":", 1)[1])
    if not ticket:
        await callback.answer("Звернення не знайдено.", show_alert=True)
        return

    await state.clear()
    await state.set_state(AdminReply.waiting_text)
    await state.update_data(ticket_id=str(ticket["id"]))
    await callback.message.answer(
        f"Відповідь для <b>{html.escape(ticket['name'])}</b>\n"
        f"Звернення #{ticket['id']} · {html.escape(ticket['category'])}\n"
        f"Тема: <i>{html.escape(topic_of(ticket))}</i>\n\n"
        "Напишіть текст відповіді одним повідомленням:",
        parse_mode="HTML",
        reply_markup=cancel_reply_kb(),
    )
    await callback.answer()


@dp.callback_query(F.data == "cancel_reply")
async def admin_cancel_reply(callback: CallbackQuery, state: FSMContext) -> None:
    if not is_admin_callback(callback):
        await callback.answer()
        return
    await state.clear()
    await callback.message.edit_text("Відповідь скасовано.")
    await callback.answer()


@dp.message(ADMIN, AdminReply.waiting_text, F.text)
async def admin_send_reply(message: Message, state: FSMContext, bot: Bot) -> None:
    data = await state.get_data()
    ticket = TICKETS.get(data.get("ticket_id") or "")
    if not ticket:
        await state.clear()
        await message.reply("Звернення не знайдено. Натисніть «Відповісти» під карткою ще раз.")
        return

    text = message.text.strip()
    if len(text) > MAX_REPLY:
        await message.reply(f"Відповідь завелика ({len(text)}). Скоротіть до {MAX_REPLY} символів.")
        return

    try:
        await admin_reply(bot, ticket, text)
    except Exception as exc:
        await message.reply(f"Не вдалося надіслати: {exc}")
        return

    await state.clear()
    await message.reply(f"Відповідь на #{ticket['id']} надіслана користувачу {ticket['name']}.")


@dp.callback_query(F.data.startswith("st:"))
async def admin_status(callback: CallbackQuery, bot: Bot) -> None:
    if not is_admin_callback(callback):
        await callback.answer()
        return
    _, tid, status = callback.data.split(":")
    ticket = TICKETS.get(tid)
    if not ticket or status not in STATUS_LABELS:
        await callback.answer("Звернення не знайдено.", show_alert=True)
        return
    await set_status(bot, ticket, status)
    await refresh_card(callback, ticket)
    await callback.answer(f"Статус: {STATUS_LABELS[status]}")


@dp.callback_query(F.data.startswith("block:") | F.data.startswith("unblock:"))
async def admin_block(callback: CallbackQuery, bot: Bot) -> None:
    if not is_admin_callback(callback):
        await callback.answer()
        return
    action, uid_s, tid = callback.data.split(":")
    uid = int(uid_s)
    if action == "block" and uid in core.ADMIN_IDS | {ADMIN_CHAT_ID}:
        await callback.answer("Себе заблокувати не можна.", show_alert=True)
        return
    await block_user(bot, uid, action == "block")
    ticket = TICKETS.get(tid)
    if ticket:
        await refresh_card(callback, ticket)
    await callback.answer("Користувача заблоковано." if action == "block" else "Користувача розблоковано.")


@dp.message(ADMIN, Command("blocked"))
async def cmd_blocked(message: Message) -> None:
    if not BLOCKED:
        await message.answer("Список заблокованих порожній.")
        return
    await message.answer(
        "Заблоковані (ID):\n" + "\n".join(f"<code>{uid}</code>" for uid in sorted(BLOCKED))
        + "\n\nРозблокувати: /unblock ID",
        parse_mode="HTML",
    )


@dp.message(ADMIN, Command("unblock"))
async def cmd_unblock(message: Message, bot: Bot) -> None:
    parts = (message.text or "").split()
    if len(parts) != 2 or not parts[1].isdigit():
        await message.answer("Використання: /unblock ID")
        return
    uid = int(parts[1])
    if uid not in BLOCKED:
        await message.answer("Цього користувача немає у списку заблокованих.")
        return
    await block_user(bot, uid, False)
    await message.answer(f"Користувача {uid} розблоковано.")


# ---------------------------------------------------------------- меню

@dp.message(PRIVATE, F.text == "Повідомити про проблему")
async def start_bug_report(message: Message, state: FSMContext) -> None:
    await state.clear()
    await state.set_state(TicketForm.waiting_description)
    await state.update_data(category="Проблема", media=[])
    await message.answer("Опишіть детально, що саме сталося:", reply_markup=cancel_kb())


@dp.message(PRIVATE, F.text == "Запропонувати ідею")
async def start_idea(message: Message, state: FSMContext) -> None:
    await state.clear()
    await state.set_state(TicketForm.waiting_description)
    await state.update_data(category="Ідея", media=[])
    await message.answer("Опишіть вашу ідею:", reply_markup=cancel_kb())


@dp.callback_query(F.data == "cancel")
async def cancel_callback(callback: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    await callback.message.edit_text("Дію скасовано.")
    await callback.message.answer("Оберіть розділ:", reply_markup=main_menu_kb())
    await callback.answer()


# ---------------------------------------------------------------- опис

@dp.message(PRIVATE, TicketForm.waiting_description, F.text)
async def got_description(message: Message, state: FSMContext, bot: Bot) -> None:
    text = message.text.strip()
    if len(text) > MAX_DESCRIPTION:
        await message.answer(
            f"Опис завеликий ({len(text)} символів). Скоротіть його до {MAX_DESCRIPTION} і надішліть ще раз.",
            reply_markup=cancel_kb(),
        )
        return
    await state.update_data(description=text)

    if not ALLOW_MEDIA:
        category = await deliver_ticket(bot, message.from_user, state)
        if category:
            await message.answer(_done_text(category), reply_markup=main_menu_kb())
        else:
            await message.answer("Забагато звернень за годину. Спробуйте пізніше.", reply_markup=main_menu_kb())
        return

    await state.set_state(TicketForm.waiting_media)
    await message.answer(
        "За потреби прикріпіть скріншоти або відео (можна кілька поспіль).\n"
        "Голосові, кружечки, стікери, GIF та файли заборонені.\n"
        "Коли будете готові — натисніть «Готово, надіслати».",
        reply_markup=media_step_kb(),
    )


@dp.message(PRIVATE, TicketForm.waiting_description)
async def description_not_text(message: Message) -> None:
    await message.answer("Спочатку надішліть опис текстом.", reply_markup=cancel_kb())


# ---------------------------------------------------------------- вкладення

@dp.message(PRIVATE, TicketForm.waiting_media, F.document)
async def reject_document(message: Message) -> None:
    await _safe_delete(message)
    await message.answer(
        "Надсилати файли та документи заборонено. Додавайте лише фото або відео, або натисніть «Готово, надіслати».",
        reply_markup=media_step_kb(),
    )


@dp.message(PRIVATE, TicketForm.waiting_media)
async def collect_media(message: Message, state: FSMContext) -> None:
    data = await state.get_data()
    media: list[dict] = data.get("media", [])

    file_id = None
    kind = None
    if message.photo:
        kind = "photo"
        file_id = message.photo[-1].file_id
    elif message.video:
        kind = "video"
        file_id = message.video.file_id

    if not file_id or not kind:
        await _safe_delete(message)
        await message.answer(
            "Дозволено лише фото та відео. Натисніть «Готово, надіслати».",
            reply_markup=media_step_kb(),
        )
        return

    if len(media) >= MAX_MEDIA:
        await message.answer(
            f"Максимум {MAX_MEDIA} вкладень. Натисніть «Готово, надіслати».",
            reply_markup=media_step_kb(),
        )
        return

    media.append({"kind": kind, "file_id": file_id})
    await state.update_data(media=media)
    await message.answer(
        f"Вкладення додано (усього: {len(media)}). Можете прикріпити ще фото/відео або надіслати.",
        reply_markup=media_step_kb(),
    )


# ---------------------------------------------------------------- відправка

async def deliver_ticket(bot: Bot, user: User, state: FSMContext) -> str | None:
    """Створює звернення й надсилає картку адміну. Повертає категорію або None (ліміт)."""
    data = await state.get_data()
    await state.clear()
    if rate_limited(user.id):
        return None
    ticket = await create_ticket(
        user.id, user.full_name, user.username,
        data.get("category", "Звернення"), data.get("description", ""), data.get("media", []),
    )
    await send_card(bot, ticket)
    return ticket["category"]


def _done_text(category: str) -> str:
    if category == "Проблема":
        return "Дякуємо за звернення! Ваш баг буде опрацьовано."
    if category == "Ідея":
        return "Дякуємо за ідею! Ми її обов'язково розглянемо."
    return "Дякуємо за звернення! Ми його опрацюємо."


@dp.callback_query(TicketForm.waiting_media, F.data == "send_now")
async def send_ticket_callback(callback: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    category = await deliver_ticket(bot, callback.from_user, state)
    await callback.message.edit_text(
        _done_text(category) if category else "Забагато звернень за годину. Спробуйте пізніше."
    )
    await callback.message.answer("Оберіть розділ:", reply_markup=main_menu_kb())
    await callback.answer()


@dp.callback_query(F.data == "send_now")
async def send_ticket_stale(callback: CallbackQuery) -> None:
    await callback.answer("Це звернення вже неактуальне. Почніть спочатку з меню.", show_alert=True)


# ---------------------------------------------------------------- чат адміністратора

@dp.message(ADMIN, F.reply_to_message)
async def admin_reply_to_user(message: Message, bot: Bot) -> None:
    # Запасний спосіб: Reply на картку звернення (кнопка «Відповісти» зручніша).
    replied = message.reply_to_message
    target_user_id = extract_user_id_from_admin_text(replied.text or replied.caption)

    if not target_user_id:
        await message.reply("Не вдалося визначити ID користувача. Зробіть Reply саме на картку звернення з ID.")
        return
    if not message.text:
        await message.reply("Відповідь підтримується лише текстом.")
        return

    try:
        await bot.send_message(
            target_user_id,
            f"<b>Відповідь підтримки:</b>\n{html.escape(message.text)}",
            parse_mode="HTML",
        )
        await message.reply("Відповідь надіслано користувачу.")
    except Exception as exc:
        await message.reply(f"Помилка надсилання: {exc}")


@dp.message(ADMIN)
async def admin_ignore_other(message: Message) -> None:
    return


@dp.message(PRIVATE)
async def fallback_menu(message: Message) -> None:
    await message.answer("Оберіть розділ на клавіатурі нижче.", reply_markup=main_menu_kb())


# ---------------------------------------------------------------- веб-сервер і запуск

async def index_page(request: web.Request) -> web.StreamResponse:
    return web.FileResponse(WEBAPP_DIR / "index.html", headers={"Cache-Control": "no-cache"})


async def health(request: web.Request) -> web.Response:
    return web.Response(text="ok")


def build_web_app(bot: Bot) -> web.Application:
    app = web.Application(middlewares=[auth_middleware], client_max_size=25 * 1024 * 1024)
    app["bot"] = bot
    app.router.add_get("/", index_page)
    app.router.add_get("/app", index_page)
    app.router.add_get("/health", health)
    setup_routes(app)
    return app


async def main() -> None:
    await init_db()
    bot = Bot(token=BOT_TOKEN)
    app = build_web_app(bot)

    if WEBAPP_URL:
        try:
            await bot.set_chat_menu_button(
                menu_button=MenuButtonWebApp(text="Центр підтримки", web_app=WebAppInfo(url=WEBAPP_URL))
            )
        except Exception:
            logging.exception("Не вдалося встановити кнопку меню")

    if PUBLIC_URL:
        # Режим вебхука (хостинг): Telegram сам надсилає оновлення на наш сервер.
        from aiogram.webhook.aiohttp_server import SimpleRequestHandler, setup_application

        secret = hashlib.sha256(BOT_TOKEN.encode()).hexdigest()[:32]
        path = f"/webhook/{secret}"
        SimpleRequestHandler(dp, bot, secret_token=secret).register(app, path=path)
        setup_application(app, dp, bot=bot)

        async def on_startup(_: web.Application) -> None:
            await bot.set_webhook(PUBLIC_URL + path, secret_token=secret,
                                  allowed_updates=dp.resolve_used_update_types())

        app.on_startup.append(on_startup)
        runner = web.AppRunner(app)
        await runner.setup()
        await web.TCPSite(runner, "0.0.0.0", PORT).start()
        logging.info("Вебхук увімкнено, порт %s", PORT)
        await asyncio.Event().wait()
    else:
        # Локальний режим: опитування Telegram + веб-сервер для міні-застосунку.
        await bot.delete_webhook()
        runner = web.AppRunner(app)
        await runner.setup()
        await web.TCPSite(runner, "0.0.0.0", PORT).start()
        logging.info("Локальний режим (polling), порт %s", PORT)
        await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
