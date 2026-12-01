import logging
from typing import Any, Awaitable, Callable, Dict
from aiogram import BaseMiddleware
from aiogram.types import CallbackQuery, Message, TelegramObject
from config.settings import OWNER_ID
from database.db import is_admin

logger = logging.getLogger(__name__)


class AdminAuthMiddleware(BaseMiddleware):
    """
    میدل‌ور امنیتی پنل مدیریت:
    فقط به مالک اصلی (OWNER_ID) و ادمین‌های ثبت‌شده در دیتابیس اجازه اجرا می‌دهد.
    """

    async def __call__(
        self,
        handler: Callable[[TelegramObject, Dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: Dict[str, Any],
    ) -> Any:
        user = data.get("event_from_user")

        # اگر رویداد فاقد فرستنده مشخص بود (مثلاً پست کانال)، نادیده گرفته شود
        if user is None:
            return None

        # ربات‌ها مجاز به اجرای دستورات مدیریتی نیستند
        if getattr(user, "is_bot", False):
            return None

        user_id: int = user.id

        # بررسی دسترسی مالک یا ادمین ثبت‌شده در دیتابیس
        if user_id == OWNER_ID or await is_admin(user_id):
            data["is_owner"] = (user_id == OWNER_ID)
            return await handler(event, data)

        # ثبت تلاش غیرمجاز در لاگ ترمینال
        username_str = f"@{user.username}" if user.username else "بدون یوزرنیم"
        logger.warning(
            f"تلاش غیرمجاز برای دسترسی به پنل مدیریت | نام: {user.full_name} ({username_str}) | آیدی: {user_id}"
        )

        # پاسخ مناسب بدون ایجاد اسپم در گروه‌ها
        if isinstance(event, CallbackQuery):
            await event.answer("⛔️ شما دسترسی مدیریت این ربات را ندارید.", show_alert=True)
        elif isinstance(event, Message) and event.chat.type == "private":
            await event.answer("⛔️ دسترسی غیرمجاز. این ربات فقط برای ادمین‌های مجاز فعال است.")

        return None

    