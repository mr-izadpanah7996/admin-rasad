import asyncio
import logging
from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramNetworkError, TelegramUnauthorizedError
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    BotCommand,
    BotCommandScopeAllGroupChats,
    BotCommandScopeAllPrivateChats,
)
from bot_admin.handlers import admin_router
from bot_admin.middlewares import AdminAuthMiddleware
from config.settings import BOT_TOKEN

logger = logging.getLogger(__name__)

# ساخت نمونه سراسری Bot و Dispatcher
bot = Bot(
    token=BOT_TOKEN,
    default=DefaultBotProperties(parse_mode=ParseMode.HTML),
)
dp = Dispatcher(storage=MemoryStorage())

# ثبت لایه امنیتی روی تمام رویدادهای ورودی (Message, CallbackQuery و ...)
dp.update.outer_middleware(AdminAuthMiddleware())

# اتصال روتر دستورات و دکمه‌های پنل مدیریت
dp.include_router(admin_router)


async def _register_bot_commands() -> None:
    """ثبت لیست دستورات سریع فقط در چت‌های خصوصی و حذف آن از گروه‌ها."""
    commands = [
        BotCommand(command="start", description="باز کردن پنل مدیریت ربات"),
        BotCommand(command="on", description="روشن کردن رصد و انتشار زنده"),
        BotCommand(command="off", description="خاموش کردن موقت رصد"),
        BotCommand(command="status", description="گزارش و آمار ۲۴ ساعت اخیر"),
        BotCommand(command="channels", description="لیست کانال‌های مبدا"),
        BotCommand(command="addchannel", description="افزودن کانال مبدا جدید"),
        BotCommand(command="delchannel", description="حذف کانال مبدا"),
    ]
    try:
        await bot.set_my_commands(commands, scope=BotCommandScopeAllPrivateChats())
        await bot.delete_my_commands(scope=BotCommandScopeAllGroupChats())
    except Exception as e:
        logger.warning(f"خطا در تنظیم لیست دستورات منوی ربات: {e}")


async def _connect_bot_with_retry() -> None:
    """اتصال اولیه ایمن به Bot API با تلاش مجدد در صورت کندی یا قطعی موقت شبکه."""
    attempt = 0
    while True:
        attempt += 1
        try:
            me = await bot.get_me()
            logger.info(f"ربات پنل مدیریت aiogram متصل شد | ربات: {me.full_name} (@{me.username})")
            await bot.delete_webhook(drop_pending_updates=True)
            return
        except TelegramUnauthorizedError:
            raise RuntimeError("❌ توکن ربات (BOT_TOKEN) در فایل .env نامعتبر است!")
        except (TelegramNetworkError, asyncio.TimeoutError) as e:
            logger.warning(f"خطای شبکه در اتصال ربات مدیریتی (تلاش {attempt})؛ تلاش مجدد تا ۵ ثانیه دیگر: {e}")
            await asyncio.sleep(5)


async def start_admin_bot() -> None:
    """شروع دریافت آپدیت‌های پنل مدیریت aiogram (سازگار با اجرای هم‌زمان Telethon)."""
    await _connect_bot_with_retry()
    await _register_bot_commands()

    await dp.start_polling(
        bot,
        polling_timeout=30,
        allowed_updates=dp.resolve_used_update_types(),
        handle_signals=False,
    )


async def stop_admin_bot() -> None:
    """بستن ایمن نشست HTTP ربات aiogram هنگام خاموش شدن برنامه."""
    try:
        await dp.stop_polling()
    except RuntimeError:
        # در صورتی که Polling هنوز شروع نشده یا قبلاً متوقف شده باشد
        pass
    except Exception as e:
        logger.debug(f"جزئیات توقف Polling: {e}")
    finally:
        await bot.session.close()
        logger.info("نشست ربات پنل مدیریت aiogram به‌صورت ایمن بسته شد.")

        