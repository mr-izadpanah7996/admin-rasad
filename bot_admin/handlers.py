import asyncio
import html
import logging
from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandObject
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    CallbackQuery,
    Message,
    MessageOriginChannel,
    MessageOriginUser,
)
from bot_admin.keyboards import (
    get_admins_menu_keyboard,
    get_cancel_keyboard,
    get_channels_menu_keyboard,
    get_limit_menu_keyboard,
    get_main_menu_keyboard,
    get_remove_admin_keyboard,
    get_remove_channel_keyboard,
    get_stats_menu_keyboard,
)
from config.settings import (
    MAX_NEWS_CHECK_LIMIT,
    MIN_NEWS_CHECK_LIMIT,
    OWNER_ID,
    TARGET_CHANNEL_USERNAME,
)
from database.cleanup import run_cleanup_once
from database.db import (
    add_admin,
    add_source_channel,
    get_24h_stats,
    get_all_admins,
    get_duplicate_check_limit,
    get_source_channels,
    is_bot_active,
    remove_admin,
    remove_source_channel,
    set_bot_active,
    set_duplicate_check_limit,
)
from telethon_worker.client import join_and_resolve_channel, leave_channel_safely

logger = logging.getLogger(__name__)
admin_router = Router(name="admin_router")

# قفل جلوگیری از اجرای هم‌زمان پاک‌سازی دستی دیتابیس
_MANUAL_CLEANUP_LOCK = asyncio.Lock()


class AdminStates(StatesGroup):
    waiting_for_channel = State()
    waiting_for_admin_id = State()
    waiting_for_dup_limit = State()


# ==========================================
# ۱. توابع کمکی ساخت متن گزارش‌ها و منوها
# ==========================================

async def _build_main_menu_text() -> str:
    active = await is_bot_active()
    channels = await get_source_channels()
    dup_limit = await get_duplicate_check_limit()
    status_label = "🟢 روشن و در حال رصد زنده" if active else "🔴 خاموش (متوقف)"

    return (
        f"🛡 <b>پنل مدیریت ربات ادمین هوشمند پرسپولیس</b>\n\n"
        f"• وضعیت سیستم: <b>{status_label}</b>\n"
        f"• کانال مقصد: <b>{html.escape(TARGET_CHANNEL_USERNAME)}</b>\n"
        f"• تعداد کانال‌های مبدا فعال: <b>{len(channels)} کانال</b>\n"
        f"• خشاب ضدتکرار فعلی: <b>{dup_limit} پست اخیر</b>\n\n"
        f"از دکمه‌های زیر برای کنترل و مدیریت ربات استفاده کنید:"
    )


async def _build_limit_menu_text() -> str:
    current_limit = await get_duplicate_check_limit()
    return (
        f"♻️ <b>تنظیم پویای خشاب ضدتکرار</b>\n\n"
        f"مقدار فعلی: <b>{current_limit} پست اخیر</b>\n\n"
        f"هر پستی که دریافت شود، با <b>{current_limit}</b> خبر آخر مقایسه می‌شود تا تکراری نباشد.\n"
        f"• روزهای شلوغ و پرخبر: عدد را روی <b>60 تا 100</b> بگذارید.\n"
        f"• روزهای کم‌خبر: عدد را روی <b>30 یا 40</b> بگذارید.\n\n"
        f"از دکمه‌های آماده زیر انتخاب کنید یا عدد دلخواه ({MIN_NEWS_CHECK_LIMIT} تا {MAX_NEWS_CHECK_LIMIT}) را وارد نمایید:"
    )


async def _build_channels_text() -> str:
    channels = await get_source_channels()
    if not channels:
        return (
            "📡 <b>مدیریت کانال‌های مبدا</b>\n\n"
            "هنوز هیچ کانال مبدایی ثبت نشده است.\n"
            "با دکمه «افزودن کانال مبدا» کانال‌های خبری مورد نظر را اضافه کنید."
        )

    total = len(channels)
    display_limit = 30
    lines = [f"📡 <b>لیست کانال‌های مبدا فعال ({total} کانال):</b>\n"]

    for idx, ch in enumerate(channels[:display_limit], start=1):
        title = html.escape(ch.get("title") or "بدون عنوان")
        uname = f"@{ch['username']}" if ch.get("username") else f"<code>{ch['channel_id']}</code>"
        lines.append(f"{idx}. <b>{title}</b> — {uname}")

    if total > display_limit:
        lines.append(
            f"\n<i>... و {total - display_limit} کانال دیگر (برای مشاهده کامل و حذف، وارد بخش «حذف کانال مبدا» شوید).</i>"
        )

    return "\n".join(lines)


async def _build_stats_text() -> str:
    active = await is_bot_active()
    channels = await get_source_channels()
    dup_limit = await get_duplicate_check_limit()
    stats = await get_24h_stats()
    status_label = "🟢 روشن" if active else "🔴 خاموش"

    return (
        f"📊 <b>گزارش عملکرد ۲۴ ساعت اخیر</b>\n\n"
        f"• وضعیت فعلی ربات: <b>{status_label}</b>\n"
        f"• کانال‌های تحت نظر: <b>{len(channels)} کانال</b>\n"
        f"• خشاب ضدتکرار فعلی: <b>{dup_limit} پست اخیر</b>\n"
        f"──────────────────\n"
        f"✅ پست‌های منتشرشده: <b>{stats['published']}</b>\n"
        f"♻️ خبر/رسانه تکراری مسدودشده: <b>{stats['duplicate_blocked']}</b>\n"
        f"🖼 واترمارک جایگزین‌شده با لوگو: <b>{stats['wm_replaced']}</b>\n"
        f"🚫 ویدیو با واترمارک متحرک ردشده: <b>{stats['animated_wm_blocked']}</b>"
    )


async def _safe_edit_message(callback: CallbackQuery, text: str, reply_markup) -> None:
    """ویرایش امن پیام پنل با جلوگیری از خطای تکراری بودن متن."""
    if not callback.message:
        return
    try:
        await callback.message.edit_text(
            text=text,
            reply_markup=reply_markup,
            parse_mode="HTML",
            disable_web_page_preview=True,
        )
    except TelegramBadRequest as e:
        if "message is not modified" not in str(e):
            logger.warning(f"خطا در ویرایش پیام پنل: {e}")


# ==========================================
# ۲. دستورات اسلش (Commands)
# ==========================================

@admin_router.message(Command("start", "panel", "menu"))
async def cmd_start(message: Message, state: FSMContext, is_owner: bool = False) -> None:
    await state.clear()
    active = await is_bot_active()
    dup_limit = await get_duplicate_check_limit()
    text = await _build_main_menu_text()
    await message.answer(
        text=text,
        reply_markup=get_main_menu_keyboard(is_active=active, is_owner=is_owner, dup_limit=dup_limit),
        parse_mode="HTML",
    )


@admin_router.message(Command("on"))
async def cmd_turn_on(message: Message, is_owner: bool = False) -> None:
    await set_bot_active(True)
    dup_limit = await get_duplicate_check_limit()
    actor_id = message.from_user.id if message.from_user else 0
    logger.info(f"ربات توسط ادمین ({actor_id}) روشن شد.")
    await message.answer(
        "🟢 <b>سیستم رصد و انتشار روشن شد.</b>\nپست‌های جدید کانال‌های مبدا به‌صورت زنده پردازش و منتشر می‌شوند.",
        reply_markup=get_main_menu_keyboard(is_active=True, is_owner=is_owner, dup_limit=dup_limit),
        parse_mode="HTML",
    )


@admin_router.message(Command("off"))
async def cmd_turn_off(message: Message, is_owner: bool = False) -> None:
    await set_bot_active(False)
    dup_limit = await get_duplicate_check_limit()
    actor_id = message.from_user.id if message.from_user else 0
    logger.info(f"ربات توسط ادمین ({actor_id}) خاموش شد.")
    await message.answer(
        "🔴 <b>سیستم رصد و انتشار متوقف شد.</b>\nتا زمان روشن کردن مجدد، هیچ پستی منتشر نخواهد شد.",
        reply_markup=get_main_menu_keyboard(is_active=False, is_owner=is_owner, dup_limit=dup_limit),
        parse_mode="HTML",
    )


@admin_router.message(Command("limit"))
async def cmd_set_limit(message: Message, command: CommandObject) -> None:
    if not command.args:
        current_limit = await get_duplicate_check_limit()
        text = await _build_limit_menu_text()
        await message.answer(
            text=text,
            reply_markup=get_limit_menu_keyboard(current_limit),
            parse_mode="HTML",
        )
        return

    raw_arg = command.args.strip()
    if not raw_arg.isdigit():
        await message.answer(
            f"❌ لطفاً یک عدد صحیح بین <b>{MIN_NEWS_CHECK_LIMIT}</b> تا <b>{MAX_NEWS_CHECK_LIMIT}</b> وارد کنید.\n"
            f"مثال: <code>/limit 60</code>",
            parse_mode="HTML",
        )
        return

    new_val = int(raw_arg)
    saved_val = await set_duplicate_check_limit(new_val)
    actor_id = message.from_user.id if message.from_user else 0
    logger.info(f"خشاب ضدتکرار توسط ادمین ({actor_id}) روی {saved_val} تنظیم شد.")
    await message.answer(
        f"✅ خشاب ضدتکرار با موفقیت روی <b>{saved_val} پست اخیر</b> تنظیم شد.",
        reply_markup=get_limit_menu_keyboard(saved_val),
        parse_mode="HTML",
    )


@admin_router.message(Command("status", "stats"))
async def cmd_status(message: Message) -> None:
    text = await _build_stats_text()
    await message.answer(
        text=text,
        reply_markup=get_stats_menu_keyboard(),
        parse_mode="HTML",
    )


@admin_router.message(Command("channels"))
async def cmd_channels(message: Message) -> None:
    text = await _build_channels_text()
    await message.answer(
        text=text,
        reply_markup=get_channels_menu_keyboard(),
        parse_mode="HTML",
        disable_web_page_preview=True,
    )


@admin_router.message(Command("addchannel"))
async def cmd_add_channel(message: Message, command: CommandObject) -> None:
    if not command.args:
        await message.answer(
            "لطفاً یوزرنیم یا لینک کانال را جلوی دستور بنویسید.\nمثال: <code>/addchannel @varzesh3</code>",
            parse_mode="HTML",
        )
        return

    wait_msg = await message.answer("⏳ در حال بررسی کانال و عضویت اکانت مانیتورینگ...")
    ok, msg_text, ch_info = await join_and_resolve_channel(command.args)
    if not ok or not ch_info:
        await wait_msg.edit_text(f"❌ {html.escape(msg_text)}")
        return

    await add_source_channel(
        channel_id=ch_info["channel_id"],
        username=ch_info["username"],
        title=ch_info["title"],
    )
    logger.info(f"کانال مبدا اضافه شد: {ch_info['title']} ({ch_info['channel_id']})")
    await wait_msg.edit_text(
        f"✅ کانال <b>{html.escape(ch_info['title'])}</b> با موفقیت به لیست مانیتورینگ اضافه شد.",
        reply_markup=get_channels_menu_keyboard(),
        parse_mode="HTML",
    )


@admin_router.message(Command("delchannel"))
async def cmd_del_channel(message: Message, command: CommandObject) -> None:
    if not command.args:
        await message.answer(
            "لطفاً یوزرنیم یا آیدی عددی کانال را جلوی دستور بنویسید.\nمثال: <code>/delchannel @varzesh3</code>",
            parse_mode="HTML",
        )
        return

    removed = await remove_source_channel(command.args)
    if not removed:
        await message.answer("❌ کانالی با این مشخصات در لیست مبدا پیدا نشد.")
        return

    await leave_channel_safely(removed["channel_id"])
    logger.info(f"کانال مبدا حذف شد: {removed['title']} ({removed['channel_id']})")
    await message.answer(
        f"🗑 کانال <b>{html.escape(removed['title'])}</b> از لیست مانیتورینگ حذف شد.",
        reply_markup=get_channels_menu_keyboard(),
        parse_mode="HTML",
    )


# ==========================================
# ۳. مدیریت کلیک دکمه‌های شیشه‌ای (Callbacks)
# ==========================================

@admin_router.callback_query(F.data == "noop")
async def cb_noop(callback: CallbackQuery) -> None:
    await callback.answer()


@admin_router.callback_query(F.data.startswith("fsm:cancel:"))
async def cb_fsm_cancel(callback: CallbackQuery, state: FSMContext, is_owner: bool = False) -> None:
    await state.clear()
    data_str = callback.data or ""
    parts = data_str.split(":", 2)
    target = parts[2] if len(parts) > 2 else "menu:main"

    if target == "menu:channels":
        text = await _build_channels_text()
        await _safe_edit_message(callback, text, get_channels_menu_keyboard())
    elif target == "menu:limit":
        current_limit = await get_duplicate_check_limit()
        text = await _build_limit_menu_text()
        await _safe_edit_message(callback, text, get_limit_menu_keyboard(current_limit))
    elif target == "menu:admins" and is_owner:
        admins = await get_all_admins()
        await _safe_edit_message(
            callback,
            f"👥 <b>مدیریت ادمین‌ها</b>\nتعداد کل ادمین‌ها: <b>{len(admins)}</b>",
            get_admins_menu_keyboard(),
        )
    else:
        active = await is_bot_active()
        dup_limit = await get_duplicate_check_limit()
        text = await _build_main_menu_text()
        await _safe_edit_message(
            callback,
            text,
            get_main_menu_keyboard(is_active=active, is_owner=is_owner, dup_limit=dup_limit),
        )

    await callback.answer("عملیات لغو شد.")


@admin_router.callback_query(F.data == "menu:main")
async def cb_menu_main(callback: CallbackQuery, state: FSMContext, is_owner: bool = False) -> None:
    await state.clear()
    active = await is_bot_active()
    dup_limit = await get_duplicate_check_limit()
    text = await _build_main_menu_text()
    await _safe_edit_message(
        callback,
        text,
        get_main_menu_keyboard(is_active=active, is_owner=is_owner, dup_limit=dup_limit),
    )
    await callback.answer()


@admin_router.callback_query(F.data.startswith("bot:toggle:"))
async def cb_toggle_bot(callback: CallbackQuery, is_owner: bool = False) -> None:
    data_str = callback.data or ""
    parts = data_str.split(":")
    action = parts[2] if len(parts) > 2 else "off"
    new_state = (action == "on")
    await set_bot_active(new_state)
    dup_limit = await get_duplicate_check_limit()
    logger.info(f"وضعیت ربات از طریق پنل تغییر کرد: {'روشن' if new_state else 'خاموش'}")

    text = await _build_main_menu_text()
    await _safe_edit_message(
        callback,
        text,
        get_main_menu_keyboard(is_active=new_state, is_owner=is_owner, dup_limit=dup_limit),
    )
    await callback.answer("🟢 ربات روشن شد." if new_state else "🔴 ربات خاموش شد.")


@admin_router.callback_query(F.data == "menu:stats")
async def cb_menu_stats(callback: CallbackQuery) -> None:
    text = await _build_stats_text()
    await _safe_edit_message(callback, text, get_stats_menu_keyboard())
    await callback.answer("آمار بروزرسانی شد.")


@admin_router.callback_query(F.data == "bot:cleanup")
async def cb_manual_cleanup(callback: CallbackQuery) -> None:
    if _MANUAL_CLEANUP_LOCK.locked():
        await callback.answer("⏳ پاک‌سازی دیتابیس هم‌اکنون در حال انجام است...", show_alert=True)
        return

    async with _MANUAL_CLEANUP_LOCK:
        await callback.answer("⏳ در حال پاک‌سازی رکوردهای قدیمی...", show_alert=False)
        del_hist, del_stats = await run_cleanup_once()
        if callback.message:
            await callback.message.answer(
                f"🧹 <b>پاک‌سازی دستی دیتابیس انجام شد.</b>\n"
                f"• رکوردهای تاریخچه حذف‌شده: <b>{del_hist}</b>\n"
                f"• رکوردهای آمار حذف‌شده: <b>{del_stats}</b>",
                parse_mode="HTML",
            )


# ==========================================
# ۴. مدیریت پویای خشاب ضدتکرار
# ==========================================

@admin_router.callback_query(F.data == "menu:limit")
async def cb_menu_limit(callback: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    current_limit = await get_duplicate_check_limit()
    text = await _build_limit_menu_text()
    await _safe_edit_message(callback, text, get_limit_menu_keyboard(current_limit))
    await callback.answer()


@admin_router.callback_query(F.data.startswith("limit:set:"))
async def cb_limit_set_preset(callback: CallbackQuery) -> None:
    data_str = callback.data or ""
    parts = data_str.split(":")
    try:
        new_limit = int(parts[2])
    except (IndexError, ValueError):
        await callback.answer("مقدار نامعتبر است.", show_alert=True)
        return

    saved_limit = await set_duplicate_check_limit(new_limit)
    actor_id = callback.from_user.id if callback.from_user else 0
    logger.info(f"خشاب ضدتکرار توسط ادمین ({actor_id}) روی {saved_limit} تنظیم شد.")

    text = await _build_limit_menu_text()
    await _safe_edit_message(callback, text, get_limit_menu_keyboard(saved_limit))
    await callback.answer(f"✅ خشاب روی {saved_limit} پست تنظیم شد.", show_alert=True)


@admin_router.callback_query(F.data == "limit:custom")
async def cb_limit_custom_start(callback: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(AdminStates.waiting_for_dup_limit)
    await _safe_edit_message(
        callback,
        f"✏️ <b>وارد کردن عدد دلخواه برای خشاب ضدتکرار</b>\n\n"
        f"لطفاً یک عدد صحیح بین <b>{MIN_NEWS_CHECK_LIMIT}</b> تا <b>{MAX_NEWS_CHECK_LIMIT}</b> ارسال کنید:\n"
        f"مثال: <code>70</code>",
        get_cancel_keyboard(back_target="menu:limit"),
    )
    await callback.answer()


@admin_router.message(AdminStates.waiting_for_dup_limit)
async def fsm_receive_dup_limit(message: Message, state: FSMContext) -> None:
    if not message.text or not message.text.strip().isdigit():
        await message.answer(
            f"❌ ورودی نامعتبر است. لطفاً فقط یک عدد بین <b>{MIN_NEWS_CHECK_LIMIT}</b> تا <b>{MAX_NEWS_CHECK_LIMIT}</b> بفرستید:",
            reply_markup=get_cancel_keyboard(back_target="menu:limit"),
            parse_mode="HTML",
        )
        return

    saved_limit = await set_duplicate_check_limit(int(message.text.strip()))
    await state.clear()
    actor_id = message.from_user.id if message.from_user else 0
    logger.info(f"خشاب ضدتکرار توسط ادمین ({actor_id}) به صورت دلخواه روی {saved_limit} تنظیم شد.")

    text = await _build_limit_menu_text()
    await message.answer(
        f"✅ خشاب ضدتکرار روی <b>{saved_limit} پست اخیر</b> ذخیره شد.\n\n{text}",
        reply_markup=get_limit_menu_keyboard(saved_limit),
        parse_mode="HTML",
    )


# ==========================================
# ۵. مدیریت کانال‌های مبدا از طریق پنل و FSM
# ==========================================

@admin_router.callback_query(F.data == "menu:channels")
async def cb_menu_channels(callback: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    text = await _build_channels_text()
    await _safe_edit_message(callback, text, get_channels_menu_keyboard())
    await callback.answer()


@admin_router.callback_query(F.data == "ch:add")
async def cb_ch_add_start(callback: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(AdminStates.waiting_for_channel)
    await _safe_edit_message(
        callback,
        "➕ <b>افزودن کانال مبدا جدید</b>\n\n"
        "یکی از موارد زیر را ارسال کنید:\n"
        "1️⃣ یوزرنیم کانال (مثلاً <code>@varzesh3</code>)\n"
        "2️⃣ لینک عمومی یا خصوصی کانال (<code>https://t.me/...</code>)\n"
        "3️⃣ <b>فوروارد کردن یک پست</b> از کانال مورد نظر به این صفحه",
        get_cancel_keyboard(back_target="menu:channels"),
    )
    await callback.answer()


@admin_router.message(AdminStates.waiting_for_channel)
async def fsm_receive_channel(message: Message, state: FSMContext) -> None:
    channel_identifier: str | None = None

    if isinstance(message.forward_origin, MessageOriginChannel):
        channel_identifier = str(message.forward_origin.chat.id)
    elif message.forward_from_chat and message.forward_from_chat.type == "channel":
        channel_identifier = str(message.forward_from_chat.id)
    elif message.text:
        channel_identifier = message.text.strip()

    if not channel_identifier:
        await message.answer(
            "❌ ورودی نامعتبر است. لطفاً یوزرنیم/لینک کانال را بفرستید یا یک پست از آن کانال فوروارد کنید.",
            reply_markup=get_cancel_keyboard(back_target="menu:channels"),
        )
        return

    wait_msg = await message.answer("⏳ در حال بررسی کانال و عضویت اکانت مانیتورینگ...")
    ok, msg_text, ch_info = await join_and_resolve_channel(channel_identifier)

    if not ok or not ch_info:
        await wait_msg.edit_text(
            f"❌ {html.escape(msg_text)}\n\nلطفاً دوباره امتحان کنید یا دکمه انصراف را بزنید:",
            reply_markup=get_cancel_keyboard(back_target="menu:channels"),
        )
        return

    await add_source_channel(
        channel_id=ch_info["channel_id"],
        username=ch_info["username"],
        title=ch_info["title"],
    )
    await state.clear()
    logger.info(f"کانال مبدا از طریق پنل اضافه شد: {ch_info['title']} ({ch_info['channel_id']})")

    await wait_msg.edit_text(
        f"✅ کانال <b>{html.escape(ch_info['title'])}</b> با موفقیت اضافه شد و تحت رصد قرار گرفت.",
        reply_markup=get_channels_menu_keyboard(),
        parse_mode="HTML",
    )


@admin_router.callback_query(F.data.startswith("ch:remove_list:"))
async def cb_ch_remove_list(callback: CallbackQuery) -> None:
    data_str = callback.data or ""
    parts = data_str.split(":")
    try:
        page = int(parts[2]) if len(parts) > 2 else 0
    except ValueError:
        page = 0

    channels = await get_source_channels()
    if not channels:
        await callback.answer("لیست کانال‌های مبدا خالی است.", show_alert=True)
        return

    await _safe_edit_message(
        callback,
        "🗑 <b>حذف کانال مبدا</b>\nروی کانالی که می‌خواهید از لیست مانیتورینگ حذف شود کلیک کنید:",
        get_remove_channel_keyboard(channels, page=page),
    )
    await callback.answer()


@admin_router.callback_query(F.data.startswith("ch:del:"))
async def cb_ch_delete_confirm(callback: CallbackQuery) -> None:
    data_str = callback.data or ""
    parts = data_str.split(":")
    try:
        channel_id = int(parts[2])
    except (IndexError, ValueError):
        await callback.answer("شناسه کانال نامعتبر است.", show_alert=True)
        return

    removed = await remove_source_channel(channel_id)
    if not removed:
        await callback.answer("این کانال قبلاً حذف شده است.", show_alert=True)
        return

    await leave_channel_safely(removed["channel_id"])
    logger.info(f"کانال مبدا از طریق پنل حذف شد: {removed['title']} ({removed['channel_id']})")
    await callback.answer(f"کانال «{removed['title']}» حذف شد.", show_alert=True)

    channels = await get_source_channels()
    if channels:
        await _safe_edit_message(
            callback,
            "🗑 <b>حذف کانال مبدا</b>\nروی کانالی که می‌خواهید حذف شود کلیک کنید:",
            get_remove_channel_keyboard(channels, page=0),
        )
    else:
        text = await _build_channels_text()
        await _safe_edit_message(callback, text, get_channels_menu_keyboard())


# ==========================================
# ۶. مدیریت ادمین‌ها (مخصوص مالک اصلی OWNER_ID)
# ==========================================

@admin_router.callback_query(F.data == "menu:admins")
async def cb_menu_admins(callback: CallbackQuery, state: FSMContext, is_owner: bool = False) -> None:
    if not is_owner:
        await callback.answer("⛔️ این بخش فقط مخصوص مالک اصلی ربات است.", show_alert=True)
        return

    await state.clear()
    admins = await get_all_admins()
    lines = ["👥 <b>مدیریت ادمین‌های مجاز ربات</b>\n"]
    for idx, uid in enumerate(admins, start=1):
        role = "👑 مالک اصلی" if uid == OWNER_ID else "👤 ادمین"
        lines.append(f"{idx}. <code>{uid}</code> — {role}")

    await _safe_edit_message(callback, "\n".join(lines), get_admins_menu_keyboard())
    await callback.answer()


@admin_router.callback_query(F.data == "adm:add")
async def cb_adm_add_start(callback: CallbackQuery, state: FSMContext, is_owner: bool = False) -> None:
    if not is_owner:
        await callback.answer("⛔️ فقط مالک اصلی می‌تواند ادمین اضافه کند.", show_alert=True)
        return

    await state.set_state(AdminStates.waiting_for_admin_id)
    await _safe_edit_message(
        callback,
        "➕ <b>افزودن ادمین جدید</b>\n\n"
        "آیدی عددی کاربر مورد نظر را بفرستید یا <b>یک پیام از او برای ربات فوروارد کنید</b>:",
        get_cancel_keyboard(back_target="menu:admins"),
    )
    await callback.answer()


@admin_router.message(AdminStates.waiting_for_admin_id)
async def fsm_receive_admin_id(message: Message, state: FSMContext, is_owner: bool = False) -> None:
    if not is_owner:
        await state.clear()
        return

    new_admin_id: int | None = None
    if isinstance(message.forward_origin, MessageOriginUser):
        new_admin_id = message.forward_origin.sender_user.id
    elif message.forward_from:
        new_admin_id = message.forward_from.id
    elif message.text and message.text.strip().isdigit():
        new_admin_id = int(message.text.strip())

    if not new_admin_id:
        await message.answer(
            "❌ آیدی عددی نامعتبر است (یا تنظیمات حریم خصوصی فوروارد کاربر بسته است).\n"
            "لطفاً آیدی عددی کاربر را به‌صورت عدد ارسال کنید:",
            reply_markup=get_cancel_keyboard(back_target="menu:admins"),
        )
        return

    added = await add_admin(new_admin_id)
    await state.clear()
    if added:
        logger.info(f"ادمین جدید ({new_admin_id}) توسط مالک اضافه شد.")
        msg = f"✅ کاربر با آیدی <code>{new_admin_id}</code> به لیست ادمین‌ها اضافه شد."
    else:
        msg = f"ℹ️ کاربر <code>{new_admin_id}</code> از قبل در لیست ادمین‌ها وجود دارد."

    await message.answer(msg, reply_markup=get_admins_menu_keyboard(), parse_mode="HTML")


@admin_router.callback_query(F.data == "adm:remove_list")
async def cb_adm_remove_list(callback: CallbackQuery, is_owner: bool = False) -> None:
    if not is_owner:
        await callback.answer("⛔️ دسترسی غیرمجاز.", show_alert=True)
        return

    admins = await get_all_admins()
    removable = [uid for uid in admins if uid != OWNER_ID]
    if not removable:
        await callback.answer("هیچ ادمین فرعی برای حذف وجود ندارد.", show_alert=True)
        return

    await _safe_edit_message(
        callback,
        "🗑 <b>حذف ادمین</b>\nروی آیدی ادمینی که می‌خواهید دسترسی او لغو شود کلیک کنید:",
        get_remove_admin_keyboard(admins, owner_id=OWNER_ID),
    )
    await callback.answer()


@admin_router.callback_query(F.data.startswith("adm:del:"))
async def cb_adm_delete(callback: CallbackQuery, is_owner: bool = False) -> None:
    if not is_owner:
        await callback.answer("⛔️ دسترسی غیرمجاز.", show_alert=True)
        return

    data_str = callback.data or ""
    parts = data_str.split(":")
    try:
        target_uid = int(parts[2])
    except (IndexError, ValueError):
        await callback.answer("شناسه ادمین نامعتبر است.", show_alert=True)
        return

    if await remove_admin(target_uid):
        logger.info(f"ادمین ({target_uid}) توسط مالک حذف شد.")
        await callback.answer(f"ادمین {target_uid} حذف شد.", show_alert=True)
    else:
        await callback.answer("امکان حذف این کاربر وجود ندارد.", show_alert=True)

    admins = await get_all_admins()
    lines = ["👥 <b>مدیریت ادمین‌های مجاز ربات</b>\n"]
    for idx, uid in enumerate(admins, start=1):
        role = "👑 مالک اصلی" if uid == OWNER_ID else "👤 ادمین"
        lines.append(f"{idx}. <code>{uid}</code> — {role}")
    await _safe_edit_message(callback, "\n".join(lines), get_admins_menu_keyboard())

    