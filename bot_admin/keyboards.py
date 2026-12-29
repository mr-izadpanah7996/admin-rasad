from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from aiogram.utils.keyboard import InlineKeyboardBuilder

# حداکثر تعداد کانال قابل نمایش در هر صفحه برای جلوگیری از محدودیت ۱۰۰ دکمه تلگرام
CHANNELS_PER_PAGE: int = 15

# گزینه‌های آماده برای تغییر سریع خشاب ضدتکرار
PRESET_LIMITS: tuple[int, ...] = (30, 40, 60, 80, 100)


def get_main_menu_keyboard(
    is_active: bool,
    is_owner: bool = False,
    dup_limit: int = 40,
) -> InlineKeyboardMarkup:
    """ساخت منوی اصلی پنل مدیریت با نمایش وضعیت لحظه‌ای ربات و خشاب ضدتکرار."""
    builder = InlineKeyboardBuilder()

    if is_active:
        toggle_text = "🟢 ربات فعال است (توقف رصد)"
        toggle_cb = "bot:toggle:off"
    else:
        toggle_text = "🔴 ربات متوقف است (شروع رصد)"
        toggle_cb = "bot:toggle:on"

    builder.row(InlineKeyboardButton(text=toggle_text, callback_data=toggle_cb))
    builder.row(
        InlineKeyboardButton(text="📡 کانال‌های مبدا", callback_data="menu:channels"),
        InlineKeyboardButton(text="📊 آمار ۲۴ ساعته", callback_data="menu:stats"),
    )
    builder.row(
        InlineKeyboardButton(
            text=f"♻️ خشاب ضدتکرار ({dup_limit} پست)",
            callback_data="menu:limit",
        )
    )

    if is_owner:
        builder.row(
            InlineKeyboardButton(text="👥 مدیریت ادمین‌ها", callback_data="menu:admins"),
            InlineKeyboardButton(text="🧹 پاک‌سازی دیتابیس", callback_data="bot:cleanup"),
        )
    else:
        builder.row(
            InlineKeyboardButton(text="🧹 پاک‌سازی دیتابیس", callback_data="bot:cleanup"),
        )

    return builder.as_markup()


def get_limit_menu_keyboard(current_limit: int) -> InlineKeyboardMarkup:
    """کیبورد تنظیم سریع و دلخواه خشاب ضدتکرار."""
    builder = InlineKeyboardBuilder()

    preset_buttons: list[InlineKeyboardButton] = []
    for val in PRESET_LIMITS:
        label = f"✅ {val}" if val == current_limit else str(val)
        preset_buttons.append(
            InlineKeyboardButton(text=label, callback_data=f"limit:set:{val}")
        )
    builder.row(*preset_buttons)

    builder.row(
        InlineKeyboardButton(text="✏️ وارد کردن عدد دلخواه", callback_data="limit:custom")
    )
    builder.row(
        InlineKeyboardButton(text="🔙 بازگشت به منوی اصلی", callback_data="menu:main")
    )
    return builder.as_markup()


def get_stats_menu_keyboard() -> InlineKeyboardMarkup:
    """کیبورد صفحه گزارش و آمار ۲۴ ساعته."""
    builder = InlineKeyboardBuilder()
    builder.row(InlineKeyboardButton(text="🔄 بروزرسانی آمار", callback_data="menu:stats"))
    builder.row(InlineKeyboardButton(text="🔙 بازگشت به منوی اصلی", callback_data="menu:main"))
    return builder.as_markup()


def get_channels_menu_keyboard() -> InlineKeyboardMarkup:
    """منوی مدیریت کانال‌های مبدا."""
    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(text="➕ افزودن کانال مبدا", callback_data="ch:add"),
        InlineKeyboardButton(text="🗑 حذف کانال مبدا", callback_data="ch:remove_list:0"),
    )
    builder.row(InlineKeyboardButton(text="🔄 بروزرسانی لیست", callback_data="menu:channels"))
    builder.row(InlineKeyboardButton(text="🔙 بازگشت به منوی اصلی", callback_data="menu:main"))
    return builder.as_markup()


def get_remove_channel_keyboard(channels: list[dict], page: int = 0) -> InlineKeyboardMarkup:
    """
    ساخت لیست دکمه‌ای کانال‌های مبدا با صفحه‌بندی (Pagination)
    برای جلوگیری از محدودیت ۱۰۰ دکمه تلگرام و سهولت انتخاب.
    """
    builder = InlineKeyboardBuilder()
    total_items = len(channels)
    total_pages = max(1, (total_items + CHANNELS_PER_PAGE - 1) // CHANNELS_PER_PAGE)
    safe_page = max(0, min(page, total_pages - 1))

    start_idx = safe_page * CHANNELS_PER_PAGE
    end_idx = start_idx + CHANNELS_PER_PAGE
    page_items = channels[start_idx:end_idx]

    for ch in page_items:
        title = ch.get("title") or "بدون عنوان"
        username = f" (@{ch['username']})" if ch.get("username") else ""
        label = f"🗑 حذف: {title}{username}"
        if len(label) > 45:
            label = label[:42] + "..."
        builder.row(
            InlineKeyboardButton(
                text=label,
                callback_data=f"ch:del:{ch['channel_id']}",
            )
        )

    if total_pages > 1:
        nav_buttons: list[InlineKeyboardButton] = []
        if safe_page > 0:
            nav_buttons.append(
                InlineKeyboardButton(text="⬅️ صفحه قبل", callback_data=f"ch:remove_list:{safe_page - 1}")
            )
        nav_buttons.append(
            InlineKeyboardButton(text=f"صفحه {safe_page + 1} از {total_pages}", callback_data="noop")
        )
        if safe_page < total_pages - 1:
            nav_buttons.append(
                InlineKeyboardButton(text="صفحه بعد ➡️", callback_data=f"ch:remove_list:{safe_page + 1}")
            )
        builder.row(*nav_buttons)

    builder.row(InlineKeyboardButton(text="🔙 بازگشت به کانال‌ها", callback_data="menu:channels"))
    return builder.as_markup()


def get_admins_menu_keyboard() -> InlineKeyboardMarkup:
    """منوی مدیریت ادمین‌ها (مخصوص مالک اصلی)."""
    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(text="➕ افزودن ادمین", callback_data="adm:add"),
        InlineKeyboardButton(text="🗑 حذف ادمین", callback_data="adm:remove_list"),
    )
    builder.row(InlineKeyboardButton(text="🔙 بازگشت به منوی اصلی", callback_data="menu:main"))
    return builder.as_markup()


def get_remove_admin_keyboard(admin_ids: list[int], owner_id: int) -> InlineKeyboardMarkup:
    """ساخت لیست دکمه‌ای ادمین‌ها برای حذف (مالک اصلی در لیست حذف قرار نمی‌گیرد)."""
    builder = InlineKeyboardBuilder()

    for uid in admin_ids:
        if uid == owner_id:
            continue
        builder.row(
            InlineKeyboardButton(
                text=f"🗑 حذف ادمین: {uid}",
                callback_data=f"adm:del:{uid}",
            )
        )

    builder.row(InlineKeyboardButton(text="🔙 بازگشت به مدیریت ادمین‌ها", callback_data="menu:admins"))
    return builder.as_markup()


def get_cancel_keyboard(back_target: str = "menu:main") -> InlineKeyboardMarkup:
    """دکمه انصراف از عملیات جاری و بازگشت به منوی قبلی."""
    safe_target = back_target[:40]
    builder = InlineKeyboardBuilder()
    builder.row(InlineKeyboardButton(text="✖️ انصراف و بازگشت", callback_data=f"fsm:cancel:{safe_target}"))
    return builder.as_markup()

