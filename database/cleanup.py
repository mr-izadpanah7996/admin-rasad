import asyncio
import logging
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
import aiosqlite
from config.settings import DB_PATH, TEMP_DIR, CLEANUP_HOUR, CLEANUP_MINUTE

logger = logging.getLogger(__name__)

# تنظیم منطقه زمانی رسمی ایران برای اجرای دقیق رأس ساعت ۴ بامداد تهران
TEHRAN_TZ = ZoneInfo("Asia/Tehran")


async def run_cleanup_once() -> tuple[int, int]:
    """
    اجرای یک نوبت پاک‌سازی رکوردهای قدیمی‌تر از ۲۴ ساعت در جداول موقت،
    تخلیه فایل‌های WAL و فشرده‌سازی دیتابیس با VACUUM.
    """
    deleted_history = 0
    deleted_stats = 0

    # ۱. حذف رکوردهای منقضی‌شده از جداول موقت
    async with aiosqlite.connect(DB_PATH, timeout=15.0) as db:
        await db.execute("PRAGMA busy_timeout = 5000;")

        cursor_hist = await db.execute(
            "DELETE FROM published_history WHERE created_at < datetime('now', '-24 hours');"
        )
        deleted_history = cursor_hist.rowcount or 0

        cursor_stats = await db.execute(
            "DELETE FROM daily_stats WHERE created_at < datetime('now', '-24 hours');"
        )
        deleted_stats = cursor_stats.rowcount or 0

        await db.commit()

    # ۲. تخلیه WAL و اجرای VACUUM به صورت ایزوله (در صورت مشغول بودن لحظه‌ای دیتابیس کرش نمی‌کند)
    try:
        async with aiosqlite.connect(DB_PATH, timeout=15.0, isolation_level=None) as db:
            await db.execute("PRAGMA busy_timeout = 5000;")
            await db.execute("PRAGMA wal_checkpoint(TRUNCATE);")
            await db.execute("VACUUM;")
    except Exception as e:
        logger.warning(f"فشرده‌سازی VACUUM به دلیل مشغول بودن لحظه‌ای دیتابیس به نوبت بعد موکول شد: {e}")

    # ۳. پاک‌سازی احتیاطی فایل‌های جامانده در پوشه temp (قدیمی‌تر از ۲ ساعت)
    TEMP_DIR.mkdir(parents=True, exist_ok=True)
    now_ts = time.time()
    for item in TEMP_DIR.iterdir():
        if item.is_file() and item.name != ".gitkeep":
            try:
                if now_ts - item.stat().st_mtime > 7200:
                    item.unlink(missing_ok=True)
            except Exception as e:
                logger.warning(f"خطا در حذف فایل موقت {item.name}: {e}")

    logger.info(
        f"پاک‌سازی ۲۴ ساعته انجام شد | "
        f"تاریخچه حذف‌شده: {deleted_history} | آمار حذف‌شده: {deleted_stats}"
    )
    return deleted_history, deleted_stats


def _seconds_until_next_run(target_hour: int, target_minute: int) -> float:
    """محاسبه دقیق ثانیه‌های باقی‌مانده تا ساعت ۴:۰۰ بامداد بعدی به وقت تهران."""
    now_tehran = datetime.now(TEHRAN_TZ)
    next_run = now_tehran.replace(hour=target_hour, minute=target_minute, second=0, microsecond=0)
    if next_run <= now_tehran:
        next_run += timedelta(days=1)
    return (next_run - now_tehran).total_seconds()


async def start_daily_cleanup_task() -> None:
    """تسک پس‌زمینه دائمی برای اجرای خودکار پاک‌سازی در ساعت ۴ بامداد هر شب."""
    try:
        await run_cleanup_once()
    except Exception as e:
        logger.warning(f"خطا در پاک‌سازی اولیه هنگام راه‌اندازی: {e}")

    try:
        while True:
            wait_seconds = _seconds_until_next_run(CLEANUP_HOUR, CLEANUP_MINUTE)
            logger.info(f"پاک‌سازی خودکار بعدی در {wait_seconds / 3600:.1f} ساعت آینده (۴:۰۰ بامداد تهران) اجرا می‌شود.")
            await asyncio.sleep(wait_seconds)
            try:
                await run_cleanup_once()
            except Exception as e:
                logger.error(f"خطا در اجرای تسک پاک‌سازی روزانه: {e}", exc_info=True)
                await asyncio.sleep(60)
    except asyncio.CancelledError:
        logger.info("تسک پاک‌سازی خودکار متوقف شد.")

        