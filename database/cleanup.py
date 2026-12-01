import asyncio
import logging
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
import aiosqlite
from config.settings import DB_PATH

logger = logging.getLogger(__name__)

# منطقه زمانی رسمی ایران (تهران)
TEHRAN_TZ = ZoneInfo("Asia/Tehran")


async def run_cleanup_once() -> tuple[int, int]:
    """
    پاک‌سازی رکوردهای قدیمی‌تر از ۲۴ ساعت در جدول تاریخچه انتشار (published_history)
    و رکوردهای آمار قدیمی‌تر از ۷ روز در جدول آمار روزانه (daily_stats)،
    همراه با بهینه‌سازی حجم فایل SQLite.

    :return: تاپل (تعداد_تاریخچه_حذف‌شده, تعداد_آمار_حذف‌شده)
    """
    deleted_history = 0
    deleted_stats = 0

    try:
        async with aiosqlite.connect(DB_PATH) as db:
            # ۱. حذف رکوردهای تاریخچه انتشار قدیمی‌تر از ۲۴ ساعت
            cursor_hist = await db.execute(
                """
                DELETE FROM published_history
                WHERE published_at < datetime('now', '-24 hours')
                """
            )
            deleted_history = cursor_hist.rowcount if cursor_hist.rowcount and cursor_hist.rowcount > 0 else 0

            # ۲. حذف آمارهای روزانه قدیمی‌تر از ۷ روز برای سبک ماندن دیتابیس
            cursor_stats = await db.execute(
                """
                DELETE FROM daily_stats
                WHERE stat_date < date('now', '-7 days')
                """
            )
            deleted_stats = cursor_stats.rowcount if cursor_stats.rowcount and cursor_stats.rowcount > 0 else 0

            await db.commit()

            # ۳. فشرده‌سازی و آزادسازی فضای خالی دیتابیس (خارج از تراکنش)
            await db.execute("VACUUM")

        logger.info(
            f"🧹 پاک‌سازی دیتابیس انجام شد | تاریخچه حذف‌شده: {deleted_history} | آمار قدیمی حذف‌شده: {deleted_stats}"
        )
        return deleted_history, deleted_stats

    except Exception as e:
        logger.error(f"خطا هنگام پاک‌سازی دیتابیس SQLite: {e}", exc_info=True)
        return deleted_history, deleted_stats


def _seconds_until_next_4am_tehran() -> float:
    """محاسبه دقیق تعداد ثانیه‌های باقی‌مانده تا ساعت ۴:۰۰ بامداد بعدی به وقت تهران."""
    now_tehran = datetime.now(TEHRAN_TZ)
    target_time = now_tehran.replace(hour=4, minute=0, second=0, microsecond=0)

    # اگر الان از ساعت ۴ بامداد گذشته است، هدف را ۴ بامداد فردا قرار بده
    if now_tehran >= target_time:
        target_time += timedelta(days=1)

    return max(1.0, (target_time - now_tehran).total_seconds())


async def schedule_daily_cleanup() -> None:
    """
    حلقه زمان‌بند دائمی که هر شب رأس ساعت ۴:۰۰ بامداد به وقت تهران
    پاک‌سازی خودکار دیتابیس را اجرا می‌کند.
    """
    logger.info("⏰ زمان‌بند پاک‌سازی خودکار دیتابیس (ساعت ۴:۰۰ بامداد تهران) فعال شد.")

    while True:
        try:
            wait_seconds = _seconds_until_next_4am_tehran()
            hours = int(wait_seconds // 3600)
            minutes = int((wait_seconds % 3600) // 60)
            logger.info(f"پاک‌سازی خودکار بعدی دیتابیس تا {hours} ساعت و {minutes} دقیقه دیگر اجرا می‌شود.")

            await asyncio.sleep(wait_seconds)
            await run_cleanup_once()

            # وقفه کوتاه ۲ ثانیه‌ای برای جلوگیری از اجرای تکراری در همان ثانیه
            await asyncio.sleep(2)

        except asyncio.CancelledError:
            logger.info("زمان‌بند پاک‌سازی خودکار دیتابیس متوقف شد.")
            break
        except Exception as e:
            logger.error(f"خطای غیرمنتظره در زمان‌بند پاک‌سازی دیتابیس: {e}", exc_info=True)
            await asyncio.sleep(60)

            