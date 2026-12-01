import asyncio
import logging
import signal
import sys
from bot_admin.bot import start_admin_bot, stop_admin_bot
from config.settings import TEMP_DIR, WATERMARK_PATH
from database.cleanup import schedule_daily_cleanup
from database.db import init_db
from telethon_worker.client import start_telethon, stop_telethon, telethon_client
from telethon_worker.handlers import register_telethon_handlers


def setup_logging() -> None:
    """
    پیکربندی سیستم لاگ‌گذاری استاندارد فقط در ترمینال (stdout)
    بدون ذخیره هیچ‌گونه فایل لاگ روی دیسک.
    """
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        handlers=[logging.StreamHandler(sys.stdout)],
        force=True,
    )
    # کاهش لاگ‌های پرحجم کتابخانه‌های جانبی برای خوانایی بالای ترمینال
    logging.getLogger("telethon").setLevel(logging.WARNING)
    logging.getLogger("aiogram.event").setLevel(logging.WARNING)
    logging.getLogger("httpx").setLevel(logging.WARNING)


logger = logging.getLogger("main")


def _purge_stale_temp_files() -> None:
    """پاک‌سازی فایل‌های موقت احتمالی باقی‌مانده از اجراهای قبلی در پوشه temp."""
    if not TEMP_DIR.exists():
        return
    removed_count = 0
    for item in TEMP_DIR.iterdir():
        if item.is_file():
            try:
                item.unlink(missing_ok=True)
                removed_count += 1
            except Exception as e:
                logger.warning(f"خطا در حذف فایل موقت قدیمی {item.name}: {e}")
    if removed_count > 0:
        logger.info(f"{removed_count} فایل موقت باقی‌مانده از اجرای قبلی پاک‌سازی شد.")


async def _run_telethon_loop() -> None:
    """نگه داشتن اتصال زنده کلاینت Telethon تا زمان قطع برنامه."""
    await telethon_client.run_until_disconnected()


async def main() -> None:
    setup_logging()
    logger.info("==================================================")
    logger.info("🚀 در حال راه‌اندازی ربات ادمین هوشمند پرسپولیس...")
    logger.info("==================================================")

    # بررسی وجود فایل لوگوی واترمارک اختصاصی
    if not WATERMARK_PATH.exists():
        logger.warning(
            f"⚠️ فایل لوگوی واترمارک در مسیر '{WATERMARK_PATH}' یافت نشد! "
            f"در صورت شناسایی واترمارک کانال هواداری، فقط واترمارک قبلی محو می‌شود."
        )

    # ۱. پاک‌سازی فایل‌های موقت قدیمی و آماده‌سازی دیتابیس SQLite
    _purge_stale_temp_files()
    await init_db()
    logger.info("✅ دیتابیس SQLite با موفقیت مقداردهی و بررسی شد.")

    # ۲. اتصال کلاینت Telethon و ثبت هندلرهای مانیتورینگ زنده
    await start_telethon()
    register_telethon_handlers()

    # ۳. اجرای هم‌زمان مانیتورینگ زنده، پنل مدیریت aiogram و زمان‌بند پاک‌سازی ۴ بامداد تهران
    tasks = [
        asyncio.create_task(_run_telethon_loop(), name="telethon_worker"),
        asyncio.create_task(start_admin_bot(), name="aiogram_admin_bot"),
        asyncio.create_task(schedule_daily_cleanup(), name="daily_db_cleanup"),
    ]

    # مدیریت سیگنال‌های توقف در لینوکس و ویندوز
    loop = asyncio.get_running_loop()
    stop_event = asyncio.Event()

    def _signal_handler() -> None:
        logger.info("🛑 دستور توقف برنامه دریافت شد؛ در حال بستن ایمن سرویس‌ها...")
        stop_event.set()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, _signal_handler)
        except NotImplementedError:
            # در سیستم‌عامل ویندوز add_signal_handler پشتیبانی نمی‌شود و با KeyboardInterrupt مدیریت می‌گردد
            pass

    try:
        # انتظار تا زمانی که یا دستور توقف صادر شود یا یکی از تسک‌های اصلی با خطای بحرانی متوقف گردد
        stop_waiter = asyncio.create_task(stop_event.wait(), name="stop_waiter")
        done, pending = await asyncio.wait(
            [*tasks, stop_waiter],
            return_when=asyncio.FIRST_COMPLETED,
        )

        # بررسی اینکه آیا یکی از تسک‌های اصلی به دلیل خطا متوقف شده است یا خیر
        for finished_task in done:
            if finished_task is not stop_waiter and finished_task.exception() is not None:
                raise finished_task.exception()  # type: ignore

    finally:
        # لغو تمام تسک‌های در حال اجرا و بستن ایمن اتصالات
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

        await stop_admin_bot()
        await stop_telethon()
        _purge_stale_temp_files()
        logger.info("👋 تمام سرویس‌ها با موفقیت متوقف شدند. خدانگهدار!")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
    except Exception as fatal_err:
        logging.critical(f"❌ خطای بحرانی هنگام اجرای برنامه: {fatal_err}", exc_info=True)
        sys.exit(1)

        