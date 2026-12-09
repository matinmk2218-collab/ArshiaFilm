import asyncio
import html
import json
import logging
import os
import secrets
import string
from typing import Any

import asyncpg
from aiogram import Bot, Dispatcher, F
from aiogram.enums import ContentType
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import CommandStart
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from dotenv import load_dotenv

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
ADMIN_ID_RAW = os.getenv("ADMIN_ID", "").strip()
DATABASE_URL = os.getenv("DATABASE_URL", "").strip()
DELETE_AFTER_SECONDS = 30
WARNING_TEXT = (
    "تمام فایل‌ها رو ذخیره کن! این فایل‌ها فقط تا ۳۰ ثانیه دیگه "
    "در صفحه ربات باقی می‌مونن. بعد از اون به‌صورت خودکار حذف می‌شن."
)

if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN is not set")
ADMIN_IDS = set()
try:
    ADMIN_IDS = {
        int(value.strip())
        for value in ADMIN_ID_RAW.split(",")
        if value.strip()
    }
except ValueError:
    raise RuntimeError("ADMIN_ID must contain comma-separated numeric Telegram user IDs")

if not ADMIN_IDS:
    raise RuntimeError("ADMIN_ID must contain at least one numeric Telegram user ID")
if not DATABASE_URL:
    raise RuntimeError("DATABASE_URL is not set")

logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(name)s | %(message)s")
log = logging.getLogger("arshiafilm")

bot = Bot(BOT_TOKEN)
dp = Dispatcher()
db: asyncpg.Pool | None = None
upload_sessions: dict[int, list[dict[str, Any]]] = {}
pending_delete: set[int] = set()


def is_admin(user_id: int | None) -> bool:
    return user_id in ADMIN_IDS


def panel_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="➕ ساخت لینک", callback_data="admin:create")],
        [InlineKeyboardButton(text="🔗 لینک‌های ساخته‌شده", callback_data="admin:list")],
        [InlineKeyboardButton(text="🗑 حذف لینک", callback_data="admin:delete")],
        [InlineKeyboardButton(text="⚙️ تنظیمات ربات", callback_data="admin:settings")],
    ])


def upload_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="❌ خیر، ساخت لینک", callback_data="admin:finish")],
        [InlineKeyboardButton(text="بله، فایل دیگری دارم", callback_data="admin:more")],
    ])


def links_keyboard(rows: list[asyncpg.Record]) -> InlineKeyboardMarkup:
    buttons = []
    for row in rows:
        code = row["code"]
        count = len(json.loads(row["items"]))
        status = "🟢" if row["active"] else "⚫"
        buttons.append([InlineKeyboardButton(text=f"{status} {code} · {count} فایل", callback_data=f"admin:view:{code}")])
    buttons.append([InlineKeyboardButton(text="⬅️ پنل مدیریت", callback_data="admin:home")])
    return InlineKeyboardMarkup(inline_keyboard=buttons)


async def get_db() -> asyncpg.Pool:
    assert db is not None
    return db


async def init_db() -> None:
    pool = await get_db()
    await pool.execute("""
        CREATE TABLE IF NOT EXISTS file_links (
            code TEXT PRIMARY KEY,
            items TEXT NOT NULL,
            active BOOLEAN NOT NULL DEFAULT TRUE,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
    """)


def extract_media(message: Message) -> dict[str, Any] | None:
    fields = {
        ContentType.PHOTO: "photo",
        ContentType.VIDEO: "video",
        ContentType.DOCUMENT: "document",
        ContentType.AUDIO: "audio",
        ContentType.ANIMATION: "animation",
        ContentType.VOICE: "voice",
        ContentType.VIDEO_NOTE: "video_note",
        ContentType.STICKER: "sticker",
    }
    field = fields.get(message.content_type)
    media = getattr(message, field, None) if field else None
    if media is None:
        return None
    file_id = media[-1].file_id if field == "photo" else media.file_id
    return {"type": field, "file_id": file_id, "caption": message.caption or ""}


async def send_saved_item(chat_id: int, item: dict[str, Any]) -> Message:
    kind, file_id = item["type"], item["file_id"]
    caption = item.get("caption") or None
    methods = {
        "photo": bot.send_photo,
        "video": bot.send_video,
        "document": bot.send_document,
        "audio": bot.send_audio,
        "animation": bot.send_animation,
        "voice": bot.send_voice,
        "video_note": bot.send_video_note,
        "sticker": bot.send_sticker,
    }
    if kind not in methods:
        raise ValueError(f"Unsupported media type: {kind}")
    if kind in {"video_note", "sticker"}:
        return await methods[kind](chat_id, file_id)
    return await methods[kind](chat_id, file_id, caption=caption)


async def safe_delete_messages(chat_id: int, message_ids: list[int]) -> None:
    for message_id in message_ids:
        try:
            await bot.delete_message(chat_id, message_id)
        except TelegramAPIError as exc:
            log.info("Could not delete message %s in %s: %s", message_id, chat_id, exc)


async def expire_delivery(chat_id: int, message_ids: list[int]) -> None:
    await asyncio.sleep(DELETE_AFTER_SECONDS)
    await safe_delete_messages(chat_id, message_ids)


def make_code(length: int = 10) -> str:
    alphabet = string.ascii_letters + string.digits
    return "".join(secrets.choice(alphabet) for _ in range(length))


async def create_link(items: list[dict[str, Any]]) -> str:
    pool = await get_db()
    while True:
        code = make_code()
        try:
            await pool.execute("INSERT INTO file_links(code, items) VALUES($1, $2)", code, json.dumps(items, ensure_ascii=False))
            return code
        except asyncpg.UniqueViolationError:
            continue


@dp.message(CommandStart())
async def start_handler(message: Message) -> None:
    user_id = message.from_user.id if message.from_user else None
    if is_admin(user_id):
        await message.answer("🛠 <b>پنل مدیریت ArshiaFilm</b>", reply_markup=panel_keyboard())
        return

    payload = ""
    if message.text and len(message.text.split(maxsplit=1)) == 2:
        payload = message.text.split(maxsplit=1)[1].strip()
    if not payload or len(payload) > 64:
        return

    pool = await get_db()
    row = await pool.fetchrow("SELECT items FROM file_links WHERE code=$1 AND active=TRUE", payload)
    if row is None:
        return

    items = json.loads(row["items"])
    sent_ids: list[int] = []
    try:
        for item in items:
            sent = await send_saved_item(message.chat.id, item)
            sent_ids.append(sent.message_id)
        warning = await message.answer(WARNING_TEXT)
        sent_ids.append(warning.message_id)
        asyncio.create_task(expire_delivery(message.chat.id, sent_ids))
    except TelegramAPIError:
        log.exception("Failed to deliver link %s to chat %s", payload, message.chat.id)


@dp.callback_query(F.data.startswith("admin:"))
async def admin_callback(callback: CallbackQuery) -> None:
    if not is_admin(callback.from_user.id):
        await callback.answer()
        return

    data = callback.data or ""
    msg = callback.message
    if data == "admin:home":
        await msg.edit_text("🛠 <b>پنل مدیریت ArshiaFilm</b>", reply_markup=panel_keyboard())
    elif data == "admin:create":
        admin_id = callback.from_user.id
        upload_sessions[admin_id] = []
        pending_delete.discard(admin_id)
        await msg.edit_text(
            "📥 فایل‌ها را یکی‌یکی یا به‌صورت Forward ارسال کن. بعد از ارسال همه فایل‌ها، «پایان و ساخت لینک» را بزن.",
            reply_markup=upload_keyboard(),
        )
    elif data == "admin:finish":
        admin_id = callback.from_user.id
        items = upload_sessions.get(admin_id, [])
        if not items:
            await callback.answer("هنوز فایلی دریافت نشده است.", show_alert=True)
            return
        code = await create_link(items)
        upload_sessions.pop(admin_id, None)
        me = await bot.get_me()
        link = f"https://t.me/{me.username}?start={code}"
        await msg.edit_text(
            f"✅ لینک با موفقیت ساخته شد.\n\n📦 تعداد فایل‌ها: <b>{len(items)}</b>\n🔗 <code>{html.escape(link)}</code>",
            reply_markup=panel_keyboard(),
        )
    elif data == "admin:more":
        await msg.edit_text("عالی! فایل بعدی را ارسال کن. بعد از آخرین فایل، گزینه «خیر، ساخت لینک» را بزن.", reply_markup=upload_keyboard())
    elif data == "admin:list":
        pool = await get_db()
        rows = await pool.fetch("SELECT code, items, active FROM file_links ORDER BY created_at DESC LIMIT 50")
        if not rows:
            await msg.edit_text("هنوز لینکی ساخته نشده است.", reply_markup=panel_keyboard())
        else:
            await msg.edit_text("🔗 <b>لینک‌ها</b>\nبرای مشاهده فایل‌های هر لینک، آن را انتخاب کن:", reply_markup=links_keyboard(rows))
    elif data.startswith("admin:view:"):
        code = data.split(":", 2)[2]
        pool = await get_db()
        row = await pool.fetchrow("SELECT items, active FROM file_links WHERE code=$1", code)
        if row is None:
            await callback.answer("این لینک پیدا نشد.", show_alert=True)
            return
        items = json.loads(row["items"])
        status = "فعال 🟢" if row["active"] else "غیرفعال ⚫"
        await msg.answer(f"📦 لینک <code>{html.escape(code)}</code> · {len(items)} فایل · {status}")
        for item in items:
            try:
                await send_saved_item(callback.from_user.id, item)
            except TelegramAPIError:
                log.exception("Could not show saved item for %s", code)
        await callback.answer()
        return
    elif data == "admin:delete":
        admin_id = callback.from_user.id
        pending_delete.add(admin_id)
        upload_sessions.pop(admin_id, None)
        await msg.edit_text(
            "کد لینک یا لینک کامل را ارسال کن تا غیرفعال شود.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="⬅️ انصراف", callback_data="admin:home")]
            ]),
        )
    elif data == "admin:settings":
        pool = await get_db()
        count = await pool.fetchval("SELECT COUNT(*) FROM file_links")
        active = await pool.fetchval("SELECT COUNT(*) FROM file_links WHERE active=TRUE")
        await msg.edit_text(
            "⚙️ <b>تنظیمات ربات</b>\n"
            f"شناسه ادمین‌ها: <code>{html.escape(', '.join(map(str, sorted(ADMIN_IDS))))}</code>\n"
            f"زمان حذف پیام‌ها: <b>{DELETE_AFTER_SECONDS} ثانیه</b>\n"
            f"تعداد کل لینک‌ها: <b>{count}</b>\n"
            f"لینک‌های فعال: <b>{active}</b>\nپایگاه داده: PostgreSQL",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="⬅️ پنل مدیریت", callback_data="admin:home")]
            ]),
        )
    await callback.answer()


@dp.message(lambda message: message.from_user is not None and message.from_user.id in ADMIN_IDS)
async def admin_message_handler(message: Message) -> None:
    admin_id = message.from_user.id
    if admin_id in pending_delete:
        raw = (message.text or message.caption or "").strip()
        code = raw.rsplit("=", 1)[-1].strip() if "t.me/" in raw else raw
        pool = await get_db()
        result = await pool.execute("UPDATE file_links SET active=FALSE WHERE code=$1 AND active=TRUE", code)
        pending_delete.discard(admin_id)
        if result.endswith(" 1"):
            await message.answer("✅ لینک غیرفعال شد و دیگر فایلی ارسال نمی‌کند.", reply_markup=panel_keyboard())
        else:
            await message.answer("لینک فعال با این کد پیدا نشد.", reply_markup=panel_keyboard())
        return

    if admin_id not in upload_sessions:
        return
    item = extract_media(message)
    if item is None:
        await message.answer("لطفاً یک فایل پشتیبانی‌شده بفرست.", reply_markup=upload_keyboard())
        return
    upload_sessions[admin_id].append(item)
    await message.answer(f"✅ فایل دریافت شد. تعداد فایل‌ها: <b>{len(upload_sessions[admin_id])}</b>\n\nآیا فایل دیگری هم داری؟", reply_markup=upload_keyboard())


async def main() -> None:
    global db
    db = await asyncpg.create_pool(DATABASE_URL, min_size=1, max_size=5)
    await init_db()
    me = await bot.get_me()
    log.info("ArshiaFilm started as @%s", me.username)
    try:
        await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
    finally:
        await db.close()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
