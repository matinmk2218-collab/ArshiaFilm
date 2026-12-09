import asyncio
import html
import logging
import os
import secrets
import string
from typing import Any

from aiogram import Bot, Dispatcher, F
from aiogram.enums import ContentType
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import CommandStart
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from dotenv import load_dotenv

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
ADMIN_ID_RAW = os.getenv("ADMIN_ID", "").strip()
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

logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(name)s | %(message)s")
log = logging.getLogger("arshiafilm")

bot = Bot(BOT_TOKEN)
dp = Dispatcher()
links: dict[str, dict[str, Any]] = {}
upload_sessions: dict[int, list[dict[str, Any]]] = {}
upload_modes: dict[int, str] = {}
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


def create_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📄 ارسال تکی", callback_data="admin:single")],
        [InlineKeyboardButton(text="📚 ارسال همگانی", callback_data="admin:bulk")],
        [InlineKeyboardButton(text="⬅️ پنل مدیریت", callback_data="admin:home")],
    ])


def upload_keyboard(mode: str) -> InlineKeyboardMarkup:
    if mode == "bulk":
        return InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="✅ پایان دریافت فایل‌ها و ساخت لینک", callback_data="admin:finish")],
            [InlineKeyboardButton(text="❌ انصراف", callback_data="admin:cancel_upload")],
        ])
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="❌ خیر، ساخت لینک", callback_data="admin:finish")],
        [InlineKeyboardButton(text="بله، فایل دیگری دارم", callback_data="admin:more")],
        [InlineKeyboardButton(text="⬅️ انصراف", callback_data="admin:cancel_upload")],
    ])


def links_keyboard() -> InlineKeyboardMarkup:
    buttons = []
    for code, entry in sorted(links.items(), key=lambda item: item[1]["created_at"], reverse=True)[:50]:
        count = len(entry["items"])
        status = "🟢" if entry["active"] else "⚫"
        buttons.append([InlineKeyboardButton(text=f"{status} {code} · {count} فایل", callback_data=f"admin:view:{code}")])
    buttons.append([InlineKeyboardButton(text="⬅️ پنل مدیریت", callback_data="admin:home")])
    return InlineKeyboardMarkup(inline_keyboard=buttons)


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
    while True:
        code = make_code()
        if code not in links:
            links[code] = {"items": list(items), "active": True, "created_at": asyncio.get_running_loop().time()}
            return code


@dp.message(CommandStart())
async def start_handler(message: Message) -> None:
    # Process deep-link payloads first so admins can test their own links.
    payload = ""
    if message.text and len(message.text.split(maxsplit=1)) == 2:
        payload = message.text.split(maxsplit=1)[1].strip()

    if payload and len(payload) <= 64:
        entry = links.get(payload)
        if entry is not None and entry["active"]:
            sent_ids: list[int] = []
            try:
                for item in entry["items"]:
                    sent = await send_saved_item(message.chat.id, item)
                    sent_ids.append(sent.message_id)
                warning = await message.answer(WARNING_TEXT)
                sent_ids.append(warning.message_id)
                asyncio.create_task(expire_delivery(message.chat.id, sent_ids))
            except TelegramAPIError:
                log.exception("Failed to deliver link %s to chat %s", payload, message.chat.id)
            return

    user_id = message.from_user.id if message.from_user else None
    if is_admin(user_id):
        await message.answer("🛠 <b>پنل مدیریت ArshiaFilm</b>", reply_markup=panel_keyboard())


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
        await msg.edit_text(
            "➕ <b>ساخت لینک</b>\nروش ارسال محتوا را انتخاب کن:",
            reply_markup=create_keyboard(),
        )
    elif data in {"admin:single", "admin:bulk"}:
        admin_id = callback.from_user.id
        mode = "single" if data == "admin:single" else "bulk"
        upload_sessions[admin_id] = []
        upload_modes[admin_id] = mode
        pending_delete.discard(admin_id)
        if mode == "single":
            prompt = "📄 <b>ارسال تکی</b>\nیک فایل یا ویدئو بفرست. بعد از هر فایل می‌توانی ادامه بدهی یا لینک را بسازی."
        else:
            prompt = "📚 <b>ارسال همگانی</b>\nحالا فایل‌ها یا ویدئوها را از هر چتی Forward کن. همه فایل‌ها در یک لینک قرار می‌گیرند. وقتی تمام شد، دکمه پایان را بزن."
        await msg.edit_text(prompt, reply_markup=upload_keyboard(mode))
    elif data == "admin:cancel_upload":
        admin_id = callback.from_user.id
        upload_sessions.pop(admin_id, None)
        upload_modes.pop(admin_id, None)
        await msg.edit_text("عملیات ساخت لینک لغو شد.", reply_markup=panel_keyboard())
    elif data == "admin:finish":
        admin_id = callback.from_user.id
        items = upload_sessions.get(admin_id, [])
        if not items:
            await callback.answer("هنوز فایلی دریافت نشده است.", show_alert=True)
            return
        code = await create_link(items)
        upload_sessions.pop(admin_id, None)
        upload_modes.pop(admin_id, None)
        me = await bot.get_me()
        link = f"https://t.me/{me.username}?start={code}"
        await msg.edit_text(
            f"✅ لینک با موفقیت ساخته شد.\n\n📦 تعداد فایل‌ها: <b>{len(items)}</b>\n🔗 <code>{html.escape(link)}</code>",
            reply_markup=panel_keyboard(),
        )
    elif data == "admin:more":
        mode = upload_modes.get(callback.from_user.id, "single")
        await msg.edit_text("عالی! فایل بعدی را ارسال کن. بعد از آخرین فایل، گزینه «خیر، ساخت لینک» را بزن.", reply_markup=upload_keyboard(mode))
    elif data == "admin:list":
        if not links:
            await msg.edit_text("هنوز لینکی ساخته نشده است.", reply_markup=panel_keyboard())
        else:
            await msg.edit_text("🔗 <b>لینک‌ها</b>\nبرای مشاهده فایل‌های هر لینک، آن را انتخاب کن:", reply_markup=links_keyboard())
    elif data.startswith("admin:view:"):
        code = data.split(":", 2)[2]
        entry = links.get(code)
        if entry is None:
            await callback.answer("این لینک پیدا نشد.", show_alert=True)
            return
        items = entry["items"]
        status = "فعال 🟢" if entry["active"] else "غیرفعال ⚫"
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
        upload_modes.pop(admin_id, None)
        await msg.edit_text(
            "کد لینک یا لینک کامل را ارسال کن تا غیرفعال شود.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="⬅️ انصراف", callback_data="admin:home")]
            ]),
        )
    elif data == "admin:settings":
        count = len(links)
        active = sum(1 for entry in links.values() if entry["active"])
        await msg.edit_text(
            "⚙️ <b>تنظیمات ربات</b>\n"
            f"شناسه ادمین‌ها: <code>{html.escape(', '.join(map(str, sorted(ADMIN_IDS))))}</code>\n"
            f"زمان حذف پیام‌ها: <b>{DELETE_AFTER_SECONDS} ثانیه</b>\n"
            f"تعداد کل لینک‌ها: <b>{count}</b>\n"
            f"لینک‌های فعال: <b>{active}</b>\nذخیره‌سازی: موقت تا زمان روشن‌بودن ربات",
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
        entry = links.get(code)
        pending_delete.discard(admin_id)
        if entry is not None and entry["active"]:
            entry["active"] = False
            await message.answer("✅ لینک غیرفعال شد و دیگر فایلی ارسال نمی‌کند.", reply_markup=panel_keyboard())
        else:
            await message.answer("لینک فعال با این کد پیدا نشد.", reply_markup=panel_keyboard())
        return

    if admin_id not in upload_sessions:
        return
    item = extract_media(message)
    mode = upload_modes.get(admin_id, "single")
    if item is None:
        await message.answer("لطفاً فایل یا ویدئوی قابل پشتیبانی بفرست.", reply_markup=upload_keyboard(mode))
        return
    upload_sessions[admin_id].append(item)
    count = len(upload_sessions[admin_id])
    if mode == "bulk":
        await message.answer(
            f"✅ دریافت شد. تعداد فایل‌های این مجموعه: <b>{count}</b>\n"
            "می‌توانی فوروارد فایل‌های بعدی را ادامه بدهی؛ بعد از اتمام، دکمه پایان را بزن.",
            reply_markup=upload_keyboard(mode),
        )
    else:
        await message.answer(
            f"✅ فایل دریافت شد. تعداد فایل‌ها: <b>{count}</b>\n\nآیا فایل دیگری هم داری؟",
            reply_markup=upload_keyboard(mode),
        )


async def main() -> None:
    me = await bot.get_me()
    log.info("ArshiaFilm started as @%s", me.username)
    try:
        await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
    finally:
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
