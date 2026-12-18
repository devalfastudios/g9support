"""HTTP API міні-застосунку. Кожен запит перевіряється за підписом Telegram (initData)."""
import base64
import hashlib
import hmac
import json
import time
from io import BytesIO
from urllib.parse import parse_qsl

from aiohttp import web

from aiogram import Bot
from aiogram.types import BufferedInputFile

import core
from core import (
    ADMIN_CHAT_ID, ADMIN_IDS, ALLOW_MEDIA, BLOCKED, BOT_TOKEN, DB, MAX_DESCRIPTION, MAX_MEDIA,
    MAX_REPLY, STARTED, STATUS_LABELS, TICKETS, admin_reply, block_user, create_ticket, persist,
    rate_limited, send_card, set_status,
)

MAX_IMAGE_BYTES = 3 * 1024 * 1024


def validate_init_data(init_data: str) -> dict | None:
    try:
        pairs = dict(parse_qsl(init_data, keep_blank_values=True))
        received = pairs.pop("hash", None)
        if not received:
            return None
        check = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
        secret = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
        calc = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(calc, received):
            return None
        if time.time() - int(pairs.get("auth_date", "0")) > 86400:
            return None
        return json.loads(pairs["user"])
    except Exception:
        return None


@web.middleware
async def auth_middleware(request: web.Request, handler):
    if not request.path.startswith("/api/"):
        return await handler(request)
    user = validate_init_data(request.headers.get("X-Init-Data", ""))
    if not user:
        return web.json_response({"error": "unauthorized"}, status=401)
    uid = int(user["id"])
    request["uid"] = uid
    request["user"] = user
    request["is_admin"] = uid in ADMIN_IDS
    if uid in BLOCKED and not request["is_admin"]:
        return web.json_response({"error": "blocked"}, status=403)
    if request.path.startswith("/api/admin/") and not request["is_admin"]:
        return web.json_response({"error": "forbidden"}, status=403)
    if uid not in STARTED:
        STARTED.add(uid)
        await persist("started")
    return await handler(request)


def bad(msg: str, status: int = 400) -> web.Response:
    return web.json_response({"error": msg}, status=status)


async def body(request: web.Request) -> dict:
    try:
        data = await request.json()
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def full_name(user: dict) -> str:
    return " ".join(x for x in (user.get("first_name"), user.get("last_name")) if x) or "Користувач"


def view_mine(t: dict) -> dict:
    return {
        "id": t["id"], "category": t["category"], "text": t["text"], "status": t["status"],
        "created": t["created"], "updated": t["updated"], "messages": t["messages"],
        "shots": len(t["media"]),
    }


def view_admin(t: dict) -> dict:
    v = view_mine(t)
    v.update({
        "user_id": t["user_id"], "name": t["name"], "username": t["username"],
        "public": t.get("public", False), "votes": len(t["votes"]),
        "blocked": t["user_id"] in BLOCKED, "media": t["media"],
    })
    return v


# ------------------------------------------------------------------ користувач

async def api_me(request):
    uid = request["uid"]
    mine = sorted((t for t in TICKETS.values() if t["user_id"] == uid), key=lambda t: -t["id"])
    return web.json_response({
        "user": {"id": uid, "name": full_name(request["user"])},
        "is_admin": request["is_admin"],
        "allow_media": ALLOW_MEDIA, "max_desc": MAX_DESCRIPTION, "max_media": MAX_MEDIA,
        "tickets": [view_mine(t) for t in mine],
        "statuses": STATUS_LABELS,
    })


async def api_ticket(request):
    bot: Bot = request.app["bot"]
    data = await body(request)
    category = "Проблема" if data.get("category") == "bug" else "Ідея"
    text = str(data.get("text", "")).strip()
    if len(text) < 5:
        return bad("Опис занадто короткий.")
    if len(text) > MAX_DESCRIPTION:
        return bad(f"Опис завеликий (максимум {MAX_DESCRIPTION} символів).")

    images = data.get("images") or []
    if images and not ALLOW_MEDIA:
        return bad("Скріншоти вимкнено, надсилайте лише текст.")
    if not isinstance(images, list) or len(images) > MAX_MEDIA:
        return bad(f"Максимум {MAX_MEDIA} скріншотів.")
    blobs = []
    for img in images:
        try:
            raw = base64.b64decode(str(img).split(",", 1)[-1], validate=True)
        except Exception:
            return bad("Некоректне зображення.")
        # Приймаємо лише JPEG (клієнт сам конвертує): так нічого, крім скріншотів, не пройде.
        if not raw.startswith(b"\xff\xd8\xff") or len(raw) > MAX_IMAGE_BYTES:
            return bad("Дозволені лише зображення (JPEG) до 3 МБ.")
        blobs.append(raw)

    uid = request["uid"]
    if rate_limited(uid):
        return bad("Забагато звернень за годину. Спробуйте пізніше.", 429)

    media = []
    for raw in blobs:
        msg = await bot.send_photo(ADMIN_CHAT_ID, BufferedInputFile(raw, filename="screenshot.jpg"))
        media.append({"kind": "photo", "file_id": msg.photo[-1].file_id})

    user = request["user"]
    ticket = await create_ticket(uid, full_name(user), user.get("username"), category, text, media)
    await send_card(bot, ticket, send_media=False)  # скріншоти вже надіслано вище
    return web.json_response({"ok": True, "ticket": view_mine(ticket)})


async def api_ideas(request):
    uid = request["uid"]
    ideas = [t for t in TICKETS.values() if t["category"] == "Ідея" and t.get("public")]
    ideas.sort(key=lambda t: (-len(t["votes"]), -t["id"]))
    return web.json_response({"ideas": [
        {"id": t["id"], "text": t["text"][:400], "votes": len(t["votes"]),
         "voted": uid in t["votes"], "status": t["status"], "mine": t["user_id"] == uid}
        for t in ideas
    ]})


async def api_vote(request):
    data = await body(request)
    t = TICKETS.get(str(data.get("id")))
    if not t or t["category"] != "Ідея" or not t.get("public"):
        return bad("Ідею не знайдено.", 404)
    uid = request["uid"]
    if uid in t["votes"]:
        t["votes"].remove(uid)
    else:
        t["votes"].append(uid)
    await persist("tickets")
    return web.json_response({"votes": len(t["votes"]), "voted": uid in t["votes"]})


# ------------------------------------------------------------------ адмін

async def adm_tickets(request):
    q = request.query
    status, category, search = q.get("status", ""), q.get("category", ""), q.get("q", "").lower().strip()
    items = list(TICKETS.values())
    if status in STATUS_LABELS:
        items = [t for t in items if t["status"] == status]
    if category in ("Проблема", "Ідея"):
        items = [t for t in items if t["category"] == category]
    if search:
        items = [t for t in items if search in t["text"].lower() or search in t["name"].lower()
                 or search in t["username"].lower() or search == str(t["id"]) or search == str(t["user_id"])]
    items.sort(key=lambda t: -t["id"])
    return web.json_response({"tickets": [view_admin(t) for t in items[:200]], "total": len(items)})


async def adm_stats(request):
    week = time.time() - 7 * 86400
    items = list(TICKETS.values())
    recent = [t for t in items if t["created"] >= week]
    def count(seq, **kw):
        return sum(1 for t in seq if all(t[k] == v for k, v in kw.items()))
    return web.json_response({
        "total": len(items),
        "week": {"all": len(recent), "bugs": count(recent, category="Проблема"), "ideas": count(recent, category="Ідея")},
        "by_status": {k: count(items, status=k) for k in STATUS_LABELS},
        "blocked": len(BLOCKED), "users": len(STARTED),
        "top_ideas": [
            {"id": t["id"], "text": t["text"][:80], "votes": len(t["votes"])}
            for t in sorted((t for t in items if t["category"] == "Ідея" and t["votes"]),
                            key=lambda t: -len(t["votes"]))[:5]
        ],
    })


async def adm_reply(request):
    data = await body(request)
    t = TICKETS.get(str(data.get("id")))
    text = str(data.get("text", "")).strip()
    if not t:
        return bad("Звернення не знайдено.", 404)
    if not text or len(text) > MAX_REPLY:
        return bad(f"Текст відповіді: від 1 до {MAX_REPLY} символів.")
    try:
        await admin_reply(request.app["bot"], t, text)
    except Exception as exc:
        return bad(f"Не вдалося надіслати користувачу: {exc}", 502)
    return web.json_response({"ticket": view_admin(t)})


async def adm_status(request):
    data = await body(request)
    t = TICKETS.get(str(data.get("id")))
    if not t or data.get("status") not in STATUS_LABELS:
        return bad("Некоректний запит.")
    await set_status(request.app["bot"], t, data["status"])
    return web.json_response({"ticket": view_admin(t)})


async def adm_block(request):
    data = await body(request)
    try:
        uid = int(data.get("user_id"))
    except (TypeError, ValueError):
        return bad("Некоректний ID.")
    await block_user(request.app["bot"], uid, bool(data.get("blocked")))
    return web.json_response({"blocked": sorted(BLOCKED)})


async def adm_blocked(request):
    names = {}
    for t in TICKETS.values():
        names[t["user_id"]] = t["name"]
    return web.json_response({"blocked": [{"id": u, "name": names.get(u, "")} for u in sorted(BLOCKED)]})


async def adm_publish(request):
    data = await body(request)
    t = TICKETS.get(str(data.get("id")))
    if not t or t["category"] != "Ідея":
        return bad("Опублікувати можна лише ідею.")
    t["public"] = bool(data.get("public"))
    await persist("tickets")
    return web.json_response({"ticket": view_admin(t)})


async def adm_templates(request):
    if request.method == "POST":
        data = await body(request)
        items = [str(x).strip()[:500] for x in (data.get("templates") or []) if str(x).strip()][:20]
        DB["templates"] = items
        await persist("templates")
    return web.json_response({"templates": DB["templates"]})


async def adm_media(request):
    file_id = request.match_info["file_id"]
    if not any(m["file_id"] == file_id for t in TICKETS.values() for m in t["media"]):
        return bad("Файл не знайдено.", 404)
    buf = BytesIO()
    await request.app["bot"].download(file_id, destination=buf)
    return web.Response(body=buf.getvalue(), content_type="image/jpeg",
                        headers={"Cache-Control": "private, max-age=3600"})


def setup_routes(app: web.Application) -> None:
    r = app.router
    r.add_get("/api/me", api_me)
    r.add_post("/api/ticket", api_ticket)
    r.add_get("/api/ideas", api_ideas)
    r.add_post("/api/vote", api_vote)
    r.add_get("/api/admin/tickets", adm_tickets)
    r.add_get("/api/admin/stats", adm_stats)
    r.add_post("/api/admin/reply", adm_reply)
    r.add_post("/api/admin/status", adm_status)
    r.add_post("/api/admin/block", adm_block)
    r.add_get("/api/admin/blocked", adm_blocked)
    r.add_post("/api/admin/publish", adm_publish)
    r.add_route("*", "/api/admin/templates", adm_templates)
    r.add_get("/api/admin/media/{file_id}", adm_media)
