import logging
import os
from pathlib import Path
from dotenv import load_dotenv

logger = logging.getLogger(__name__)

# پیدا کردن مسیر ریشه پروژه (admin rasad) و بارگذاری فایل .env
BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")


def _get_env_str(key: str, default: str | None = None) -> str:
    raw_value = os.getenv(key)
    value = raw_value.strip() if raw_value is not None else ""
    if not value:
        if default is not None:
            return default.strip()
        raise ValueError(f"❌ متغیر محیطی {key} در فایل .env تنظیم نشده یا خالی است!")
    return value


def _get_env_int(key: str) -> int:
    value = _get_env_str(key)
    try:
        return int(value)
    except ValueError:
        raise ValueError(f"❌ مقدار متغیر {key} در فایل .env باید یک عدد صحیح باشد (مقدار فعلی: '{value}').")


# --- ۱. تنظیمات اکانت Telethon ---
API_ID: int = _get_env_int("API_ID")
API_HASH: str = _get_env_str("API_HASH")
SESSION_STRING: str = _get_env_str("SESSION_STRING")

# --- ۲. تنظیمات ربات مدیریتی aiogram ---
BOT_TOKEN: str = _get_env_str("BOT_TOKEN")

# --- ۳. تنظیمات هوش مصنوعی Google Gemini (با پشتیبانی از چرخش چند کلید و مدل پشتیبان) ---
_raw_gemini_keys = os.getenv("GEMINI_API_KEY") or os.getenv("GEMINI_API_KEYS") or ""
GEMINI_API_KEYS: list[str] = [k.strip() for k in _raw_gemini_keys.split(",") if k.strip()]
if not GEMINI_API_KEYS:
    raise ValueError("❌ حداقل یک کلید معتبر در GEMINI_API_KEY در فایل .env مورد نیاز است!")

GEMINI_MODEL_NAME: str = _get_env_str("GEMINI_MODEL_NAME", default="gemini-3.8-flash")
GEMINI_FALLBACK_MODEL_NAME: str = _get_env_str("GEMINI_FALLBACK_MODEL_NAME", default="gemini-3.5-flash-lite")

# --- ۴. تنظیمات کانال‌ها، گروه واسط و مالک ---
OWNER_ID: int = _get_env_int("OWNER_ID")
STAGING_GROUP_ID: int = _get_env_int("STAGING_GROUP_ID")
TARGET_CHANNEL_ID: int = _get_env_int("TARGET_CHANNEL_ID")

# یوزرنیم خالص کانال و قالب امضای پایانی کپشن
_raw_username = _get_env_str("TARGET_CHANNEL_USERNAME")
TARGET_CHANNEL_USERNAME: str = _raw_username if _raw_username.startswith("@") else f"@{_raw_username}"
CHANNEL_SIGNATURE: str = f"🔴 {TARGET_CHANNEL_USERNAME}"

# --- ۵. مسیرهای استاندارد پروژه ---
STORAGE_DIR: Path = BASE_DIR / "storage"
TEMP_DIR: Path = BASE_DIR / "temp"
ASSETS_DIR: Path = BASE_DIR / "assets"

DB_PATH: Path = STORAGE_DIR / "rasad.db"
WATERMARK_PATH: Path = ASSETS_DIR / "watermark.png"

# اطمینان از وجود پوشه‌های ضروری هنگام اجرای برنامه
STORAGE_DIR.mkdir(parents=True, exist_ok=True)
TEMP_DIR.mkdir(parents=True, exist_ok=True)
ASSETS_DIR.mkdir(parents=True, exist_ok=True)

if not WATERMARK_PATH.exists():
    logger.warning(f"فایل لوگوی واترمارک در مسیر '{WATERMARK_PATH}' یافت نشد! قبل از شروع کار، آن را ایجاد کنید.")

# --- ۶. قوانین تشخیص واترمارک، ضدتبلیغات و جلوگیری از تکرار ---
# خبرگزاری‌های رسمی، باشگاه پرسپولیس و سامانه‌های رسمی فروش بلیت که مجاز هستند
ALLOWED_NEWS_AGENCIES: list[str] = [
    "ورزش سه", "varzesh3",
    "تسنیم", "tasnim",
    "فارس", "fars", "farsnews",
    "ایسنا", "isna",
    "مهر", "mehr", "mehrnews",
    "ایرنا", "irna",
    "خبرآنلاین", "khabaronline",
    "باشگاه خبرنگاران", "yjc",
    "ایلنا", "ilna",
    "میزان", "mizan",
    "همشهری", "hamshahri",
    "فوتبالی", "footballi",
    "طرفداری", "tarafdari",
    "فوتبال ۳۶۰", "football360",
    "باشگاه پرسپولیس", "fc-perspolis", "perspolisfc",
    "footballeticket", "gishe3", "ticket", "bilit",
]

# کلیدواژه‌های قطعی پست‌های تبلیغاتی برای مسدودسازی فوری پیش از فراخوانی هوش مصنوعی
AD_BLOCK_KEYWORDS: list[str] = [
    "رزرو تبلیغ",
    "رزرو تبلیغات",
    "تعرفه تبلیغ",
    "تعرفه تبلیغات",
    "تبلیغات گسترده",
    "تبادل شبانه",
    "تبادل لیستی",
    "کد تخفیف",
    "بونوس",
    "پیش‌بینی فوتبال",
    "پیش بینی فوتبال",
    "شرط‌بندی",
    "شرط بندی",
    "کازینو",
    "انفجار",
    "فیلترشکن",
    "پروکسی پرسرعت",
    "خرید ممبر",
    "افزایش ممبر",
    "وام فوری",
    "درآمد دلاری",
    "سیگنال ارز",
]

# حداکثر فاصله مجاز برای اثر انگشت تصویری (pHash) جهت تشخیص عکس/ویدیوی تکراری
PHASH_SIMILARITY_THRESHOLD: int = 8

# تعداد پیش‌فرض و بازه مجاز خشاب ضدتکرار (قابل تغییر پویا از پنل مدیریت)
RECENT_NEWS_CHECK_LIMIT: int = 40
MIN_NEWS_CHECK_LIMIT: int = 10
MAX_NEWS_CHECK_LIMIT: int = 150

# ساعت اجرای پاک‌سازی خودکار ۲۴ ساعته دیتابیس (ساعت ۴:۰۰ بامداد)
CLEANUP_HOUR: int = 4
CLEANUP_MINUTE: int = 0

