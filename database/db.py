import aiosqlite
from config.settings import (
    DB_PATH,
    MAX_NEWS_CHECK_LIMIT,
    MIN_NEWS_CHECK_LIMIT,
    OWNER_ID,
    RECENT_NEWS_CHECK_LIMIT,
    STAGING_GROUP_ID,
    TARGET_CHANNEL_ID,
    TARGET_CHANNEL_USERNAME,
)


def normalize_channel_id(channel_id: int) -> int:
    """تبدیل استاندارد آیدی کانال‌های تلگرام به فرمت کامل -100xxxxxxxxxx."""
    cid_str = str(channel_id).strip()
    if cid_str.startswith("-100"):
        return int(cid_str)
    if cid_str.startswith("-"):
        return int(f"-100{cid_str.lstrip('-')}")
    return int(f"-100{cid_str}")


async def _connect() -> aiosqlite.Connection:
    """ایجاد اتصال امن به SQLite با تنظیم صبر هوشمند (busy_timeout) برای جلوگیری از قفل شدن."""
    db = await aiosqlite.connect(DB_PATH, timeout=10.0)
    await db.execute("PRAGMA busy_timeout = 5000;")
    return db


async def init_db() -> None:
    """ایجاد جداول دائمی و موقت، مهاجرت خودکار ستون‌های جدید و مقداردهی اولیه تنظیمات."""
    db = await _connect()
    try:
        # فعال‌سازی حالت WAL برای اجرای هم‌زمان و بدون تداخل Telethon و aiogram
        await db.execute("PRAGMA journal_mode=WAL;")
        await db.execute("PRAGMA synchronous=NORMAL;")

        # --- الف) جداول دائمی (Persistent Tables) ---
        await db.execute(f"""
            CREATE TABLE IF NOT EXISTS settings (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                is_active INTEGER NOT NULL DEFAULT 1,
                staging_group_id INTEGER NOT NULL,
                target_channel_id INTEGER NOT NULL,
                target_channel_username TEXT NOT NULL,
                duplicate_check_limit INTEGER NOT NULL DEFAULT {RECENT_NEWS_CHECK_LIMIT}
            );
        """)

        # مهاجرت خودکار برای دیتابیس‌های قدیمی که ستون duplicate_check_limit را ندارند
        async with db.execute("PRAGMA table_info(settings);") as cursor:
            columns = {row[1] for row in await cursor.fetchall()}
        if "duplicate_check_limit" not in columns:
            await db.execute(
                f"ALTER TABLE settings ADD COLUMN duplicate_check_limit INTEGER NOT NULL DEFAULT {RECENT_NEWS_CHECK_LIMIT};"
            )

        await db.execute("""
            CREATE TABLE IF NOT EXISTS admins (
                user_id INTEGER PRIMARY KEY,
                added_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
        """)

        await db.execute("""
            CREATE TABLE IF NOT EXISTS source_channels (
                channel_id INTEGER PRIMARY KEY,
                username TEXT,
                title TEXT NOT NULL,
                added_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
        """)

        # --- ب) جداول موقت ۲۴ ساعته (Ephemeral Tables) ---
        await db.execute("""
            CREATE TABLE IF NOT EXISTS published_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                text_summary TEXT,
                media_phash TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
        """)

        await db.execute("""
            CREATE TABLE IF NOT EXISTS daily_stats (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                event_type TEXT NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
        """)

        # ایجاد ایندکس برای سرعت بالای جستجو و پاک‌سازی ۲۴ ساعته
        await db.execute("CREATE INDEX IF NOT EXISTS idx_history_created ON published_history(created_at);")
        await db.execute("CREATE INDEX IF NOT EXISTS idx_stats_created ON daily_stats(created_at);")

        # درج تنظیمات اولیه از .env در صورت نبودن رکورد (فقط بار اول)
        await db.execute("""
            INSERT OR IGNORE INTO settings (
                id, is_active, staging_group_id, target_channel_id, target_channel_username, duplicate_check_limit
            ) VALUES (1, 1, ?, ?, ?, ?);
        """, (STAGING_GROUP_ID, TARGET_CHANNEL_ID, TARGET_CHANNEL_USERNAME, RECENT_NEWS_CHECK_LIMIT))

        # ثبت مالک اصلی به عنوان اولین ادمین
        await db.execute("INSERT OR IGNORE INTO admins (user_id) VALUES (?);", (OWNER_ID,))

        await db.commit()
    finally:
        await db.close()


# ==========================================
# ۱. توابع مدیریت تنظیمات و وضعیت (Settings)
# ==========================================

async def is_bot_active() -> bool:
    """بررسی روشن یا خاموش بودن سیستم پردازش و انتشار."""
    db = await _connect()
    try:
        async with db.execute("SELECT is_active FROM settings WHERE id = 1;") as cursor:
            row = await cursor.fetchone()
            return bool(row[0]) if row else False
    finally:
        await db.close()


async def set_bot_active(active: bool) -> None:
    """تغییر وضعیت روشن/خاموش سیستم."""
    db = await _connect()
    try:
        await db.execute("UPDATE settings SET is_active = ? WHERE id = 1;", (1 if active else 0,))
        await db.commit()
    finally:
        await db.close()


async def get_duplicate_check_limit() -> int:
    """دریافت تعداد پویای خشاب ضدتکرار از دیتابیس."""
    db = await _connect()
    try:
        async with db.execute("SELECT duplicate_check_limit FROM settings WHERE id = 1;") as cursor:
            row = await cursor.fetchone()
            if row and row[0] is not None:
                val = int(row[0])
                return max(MIN_NEWS_CHECK_LIMIT, min(MAX_NEWS_CHECK_LIMIT, val))
            return RECENT_NEWS_CHECK_LIMIT
    finally:
        await db.close()


async def set_duplicate_check_limit(limit: int) -> int:
    """تغییر پویای تعداد خشاب ضدتکرار در بازه مجاز و برگرداندن مقدار نهایی ذخیره‌شده."""
    safe_limit = max(MIN_NEWS_CHECK_LIMIT, min(MAX_NEWS_CHECK_LIMIT, int(limit)))
    db = await _connect()
    try:
        await db.execute(
            "UPDATE settings SET duplicate_check_limit = ? WHERE id = 1;",
            (safe_limit,),
        )
        await db.commit()
        return safe_limit
    finally:
        await db.close()


async def get_system_settings() -> dict:
    """دریافت تمام تنظیمات کانال‌ها، گروه واسط و خشاب ضدتکرار."""
    db = await _connect()
    try:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM settings WHERE id = 1;") as cursor:
            row = await cursor.fetchone()
            return dict(row) if row else {}
    finally:
        await db.close()


# ==========================================
# ۲. توابع مدیریت ادمین‌ها (Admins)
# ==========================================

async def is_admin(user_id: int) -> bool:
    """بررسی مجاز بودن کاربر برای اجرای دستورات پنل مدیریتی."""
    if user_id == OWNER_ID:
        return True
    db = await _connect()
    try:
        async with db.execute("SELECT 1 FROM admins WHERE user_id = ?;", (user_id,)) as cursor:
            return (await cursor.fetchone()) is not None
    finally:
        await db.close()


async def add_admin(user_id: int) -> bool:
    """افزودن ادمین جدید (فقط توسط مالک)."""
    db = await _connect()
    try:
        cursor = await db.execute("INSERT OR IGNORE INTO admins (user_id) VALUES (?);", (user_id,))
        await db.commit()
        return cursor.rowcount > 0
    finally:
        await db.close()


async def remove_admin(user_id: int) -> bool:
    """حذف ادمین (مالک اصلی قابل حذف نیست)."""
    if user_id == OWNER_ID:
        return False
    db = await _connect()
    try:
        cursor = await db.execute("DELETE FROM admins WHERE user_id = ?;", (user_id,))
        await db.commit()
        return cursor.rowcount > 0
    finally:
        await db.close()


async def get_all_admins() -> list[int]:
    """دریافت لیست آیدی تمام ادمین‌ها."""
    db = await _connect()
    try:
        async with db.execute("SELECT user_id FROM admins ORDER BY added_at ASC;") as cursor:
            rows = await cursor.fetchall()
            return [row[0] for row in rows]
    finally:
        await db.close()


# ==========================================
# ۳. توابع مدیریت کانال‌های مبدا (Source Channels)
# ==========================================

async def add_source_channel(channel_id: int, username: str | None, title: str) -> bool:
    """افزودن یا به‌روزرسانی کانال مبدا در لیست مانیتورینگ."""
    norm_id = normalize_channel_id(channel_id)
    clean_username = username.strip().lstrip("@") if username else None
    if clean_username == "":
        clean_username = None

    db = await _connect()
    try:
        await db.execute("""
            INSERT INTO source_channels (channel_id, username, title)
            VALUES (?, ?, ?)
            ON CONFLICT(channel_id) DO UPDATE SET
                username = excluded.username,
                title = excluded.title;
        """, (norm_id, clean_username, title.strip()))
        await db.commit()
        return True
    finally:
        await db.close()


async def remove_source_channel(identifier: str | int) -> dict | None:
    """حذف کانال مبدا با آیدی عددی یا یوزرنیم و برگرداندن مشخصات کانال حذف‌شده."""
    db = await _connect()
    try:
        db.row_factory = aiosqlite.Row
        clean_id = str(identifier).strip().lstrip("@")

        if clean_id.lstrip("-").isdigit():
            target_id = normalize_channel_id(int(clean_id))
            async with db.execute(
                "SELECT * FROM source_channels WHERE channel_id = ?;", (target_id,)
            ) as cursor:
                row = await cursor.fetchone()
        else:
            async with db.execute(
                "SELECT * FROM source_channels WHERE LOWER(username) = LOWER(?);", (clean_id,)
            ) as cursor:
                row = await cursor.fetchone()

        if not row:
            return None

        channel_data = dict(row)
        await db.execute("DELETE FROM source_channels WHERE channel_id = ?;", (channel_data["channel_id"],))
        await db.commit()
        return channel_data
    finally:
        await db.close()


async def get_source_channels() -> list[dict]:
    """دریافت لیست کامل کانال‌های مبدا فعال."""
    db = await _connect()
    try:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM source_channels ORDER BY added_at ASC;") as cursor:
            rows = await cursor.fetchall()
            return [dict(row) for row in rows]
    finally:
        await db.close()


async def get_source_channel_ids() -> set[int]:
    """دریافت مجموعه آیدی‌های عددی کانال‌های مبدا برای فیلتر سریع هندلر Telethon."""
    db = await _connect()
    try:
        async with db.execute("SELECT channel_id FROM source_channels;") as cursor:
            rows = await cursor.fetchall()
            return {row[0] for row in rows}
    finally:
        await db.close()


# ==========================================
# ۴. توابع تاریخچه ضدتکرار و آمار ۲۴ ساعته
# ==========================================

async def add_published_record(text_summary: str | None, media_phash: str | None) -> None:
    """ثبت پست منتشرشده در تاریخچه موقت ۲۴ ساعته."""
    if not text_summary and not media_phash:
        return
    db = await _connect()
    try:
        await db.execute("""
            INSERT INTO published_history (text_summary, media_phash)
            VALUES (?, ?);
        """, (text_summary, media_phash))
        await db.commit()
    finally:
        await db.close()


async def get_recent_published_records(limit: int | None = None) -> list[dict]:
    """دریافت خبرهای متنی اخیر منتشرشده در ۲۴ ساعت گذشته بر اساس تعداد پویای خشاب ضدتکرار."""
    effective_limit = limit if limit is not None else await get_duplicate_check_limit()
    db = await _connect()
    try:
        db.row_factory = aiosqlite.Row
        async with db.execute("""
            SELECT id, text_summary, media_phash, created_at
            FROM published_history
            WHERE text_summary IS NOT NULL
              AND text_summary != ''
              AND created_at >= datetime('now', '-24 hours')
            ORDER BY id DESC
            LIMIT ?;
        """, (effective_limit,)) as cursor:
            rows = await cursor.fetchall()
            return [dict(row) for row in rows]
    finally:
        await db.close()


async def get_recent_media_phashes(limit: int | None = None) -> list[str]:
    """دریافت اثر انگشت‌های تصویری اخیر ثبت‌شده در ۲۴ ساعت گذشته بر اساس خشاب ضدتکرار."""
    effective_limit = limit if limit is not None else await get_duplicate_check_limit()
    db = await _connect()
    try:
        async with db.execute("""
            SELECT media_phash
            FROM published_history
            WHERE media_phash IS NOT NULL
              AND media_phash != ''
              AND created_at >= datetime('now', '-24 hours')
            ORDER BY id DESC
            LIMIT ?;
        """, (effective_limit * 2,)) as cursor:
            rows = await cursor.fetchall()
            return [row[0] for row in rows]
    finally:
        await db.close()


async def log_daily_stat(event_type: str) -> None:
    """
    ثبت آمار رویدادهای روزانه:
    - 'published': منتشر شده در کانال اصلی
    - 'duplicate_blocked': رد شده به دلیل تکراری بودن
    - 'animated_wm_blocked': رد شده به دلیل واترمارک متحرک
    - 'wm_replaced': واترمارک کانال هواداری جایگزین شد
    - 'ad_blocked': رد شده به دلیل تبلیغاتی بودن
    """
    db = await _connect()
    try:
        await db.execute("INSERT INTO daily_stats (event_type) VALUES (?);", (event_type,))
        await db.commit()
    finally:
        await db.close()


async def get_24h_stats() -> dict[str, int]:
    """دریافت خلاصه آمار ۲۴ ساعت اخیر برای گزارش در دستور /status."""
    stats = {
        "published": 0,
        "duplicate_blocked": 0,
        "animated_wm_blocked": 0,
        "wm_replaced": 0,
        "ad_blocked": 0,
    }
    db = await _connect()
    try:
        async with db.execute("""
            SELECT event_type, COUNT(*)
            FROM daily_stats
            WHERE created_at >= datetime('now', '-24 hours')
            GROUP BY event_type;
        """) as cursor:
            rows = await cursor.fetchall()
            for event_type, count in rows:
                if event_type in stats:
                    stats[event_type] = count
        return stats
    finally:
        await db.close()

        