import asyncio
import json
import logging
import re
from pathlib import Path
from google import genai
from google.genai import types
from pydantic import BaseModel, Field
from config.settings import (
    ALLOWED_NEWS_AGENCIES,
    GEMINI_API_KEYS,
    GEMINI_FALLBACK_MODEL_NAME,
    GEMINI_MODEL_NAME,
)

logger = logging.getLogger(__name__)

# تنظیمات تایم‌اوت سریع و تلاش مجدد هنگام بروز خطای شبکه، شلوغی سرور یا محدودیت کلید
MAX_RETRY_ATTEMPTS: int = 5
RETRY_DELAY_SECONDS: float = 2.0
REQUEST_TIMEOUT_SECONDS: float = 25.0

# تنظیمات ایمنی برای جلوگیری از مسدود شدن کری‌خوانی‌ها و بحث‌های داغ فوتبالی
_SAFETY_SETTINGS = [
    types.SafetySetting(
        category=types.HarmCategory.HARM_CATEGORY_HARASSMENT,
        threshold=types.HarmBlockThreshold.BLOCK_NONE,
    ),
    types.SafetySetting(
        category=types.HarmCategory.HARM_CATEGORY_HATE_SPEECH,
        threshold=types.HarmBlockThreshold.BLOCK_NONE,
    ),
    types.SafetySetting(
        category=types.HarmCategory.HARM_CATEGORY_SEXUALLY_EXPLICIT,
        threshold=types.HarmBlockThreshold.BLOCK_NONE,
    ),
    types.SafetySetting(
        category=types.HarmCategory.HARM_CATEGORY_DANGEROUS_CONTENT,
        threshold=types.HarmBlockThreshold.BLOCK_NONE,
    ),
]


# ==========================================
# ۱. مدل‌های خروجی ساختاریافته (Structured Outputs)
# ==========================================

class ImageWatermarkResult(BaseModel):
    has_watermark: bool = Field(description="آیا روی تصویر هرگونه واترمارک، لوگو، تگ کانال یا آیدی متنی وجود دارد؟")
    is_official_agency: bool = Field(description="آیا این واترمارک متعلق به خبرگزاری‌های رسمی یا باشگاه پرسپولیس است؟")
    detected_name: str = Field(default="", description="نام خبرگزاری یا متن آیدی شناسایی‌شده روی تصویر")
    box_2d: list[int] = Field(
        default_factory=list,
        description="مختصات کادر واترمارک کانال هواداری به فرمت [ymin, xmin, ymax, xmax] در بازه 0 تا 1000. اگر واترمارک نیست یا خبرگزاری رسمی است خالی باشد."
    )
    api_failed: bool = Field(default=False, description="در صورت شکست کامل ارتباط با جمینای True می‌شود تا پست به اشتباه منتشر نشود")


class VideoWatermarkResult(BaseModel):
    has_fan_watermark: bool = Field(description="آیا واترمارک یا آیدی متعلق به کانال‌های هواداری (غیررسمی) در فریم‌ها دیده می‌شود؟")
    is_official_agency: bool = Field(description="آیا واترمارک متعلق به خبرگزاری رسمی یا شبکه تلویزیونی/باشگاه پرسپولیس است؟")
    is_moving: bool = Field(description="آیا مکان واترمارک بین فریم‌ها تغییر کرده یا متحرک/شناور است؟")
    detected_name: str = Field(default="", description="نام یا متن واترمارک شناسایی‌شده")
    box_2d: list[int] = Field(
        default_factory=list,
        description="اگر واترمارک کانال هواداری و ثابت است، مختصات آن [ymin, xmin, ymax, xmax] در بازه 0 تا 1000"
    )
    api_failed: bool = Field(default=False, description="در صورت شکست کامل ارتباط با جمینای True می‌شود تا ویدیو به اشتباه منتشر نشود")


class DuplicateCheckResult(BaseModel):
    is_duplicate: bool = Field(description="آیا موضوع و اصل خبر جدید قبلاً در لیست اخبار منتشرشده اخیر آمده است؟")
    reason: str = Field(default="", description="توضیح کوتاه فارسی درباره علت تکراری بودن یا جدید بودن خبر")


class TextProcessingResult(BaseModel):
    is_advertisement: bool = Field(
        description="آیا این پست یک تبلیغ تجاری، تبادل کانال، معرفی محصول/خدمات یا محتوای غیرمرتبط با اخبار ورزشی و فوتبال است؟ (اطلاعیه خرید بلیت بازی‌های پرسپولیس تبلیغ نیست)"
    )
    ad_reason: str = Field(
        default="",
        description="در صورت تبلیغاتی بودن، دلیل کوتاه فارسی (مثلاً: تبلیغ فروشگاه یا تبادل کانال)"
    )
    is_duplicate: bool = Field(
        description="آیا اصل خبر جدید قبلاً در لیست اخبار اخیر منتشرشده آمده است؟ (اگر تبلیغ است false بگذار)"
    )
    duplicate_reason: str = Field(
        default="",
        description="در صورت تکراری بودن، توضیح کوتاه فارسی درباره اینکه کدام خبر قبلی مشابه این است"
    )
    was_rewritten: bool = Field(
        default=False,
        description="اگر متن کپشن شخصی ادمین بود و جمله‌بندی آن تغییر داده شد True، و اگر خبر رسمی/لیست بود و دست نخورد False"
    )
    rewritten_text: str = Field(
        default="",
        description="متن نهایی آماده انتشار با حفظ پاراگراف‌بندی، خط‌فاصله‌ها (اینتر)، ایموجی‌های مرتبط و نام منبع/خبرگزاری انتهای متن (بدون آیدی کانال و بدون دایره قرمز در انتها)"
    )
    api_failed: bool = Field(
        default=False,
        description="در صورت شکست کامل ارتباط با جمینای True می‌شود تا متن خام و بررسی‌نشده منتشر نشود"
    )


# ==========================================
# ۲. توابع کمکی اعتبارسنجی مختصات، متن و فایل
# ==========================================

def _sanitize_box_2d(raw_box: list[int] | None) -> list[int]:
    """
    اعتبارسنجی و قفل کردن مختصات [ymin, xmin, ymax, xmax] در بازه استاندارد 0 تا 1000
    برای جلوگیری از کرش در کتابخانه‌های Pillow و FFmpeg.
    """
    if not raw_box or len(raw_box) != 4:
        return []
    try:
        ymin, xmin, ymax, xmax = [max(0, min(1000, int(v))) for v in raw_box]
        if ymin >= ymax or xmin >= xmax:
            return []
        return [ymin, xmin, ymax, xmax]
    except (ValueError, TypeError):
        return []


def _sanitize_model_text(text: str) -> str:
    """
    رفع باگ چاپ شدن کاراکترهای فرار (\\n) در خروجی JSON مدل
    و حذف دایره قرمز احتمالی در انتهای متن برای جلوگیری از تکرار با امضای کانال.
    """
    if not text:
        return ""
    cleaned = text.replace("\\r\\n", "\n").replace("\\n", "\n").replace("\\t", " ")
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.rstrip(" \n🔴").strip()


def _guess_mime_type(file_path: Path) -> str:
    ext = file_path.suffix.lower()
    if ext == ".png":
        return "image/png"
    if ext == ".webp":
        return "image/webp"
    return "image/jpeg"


# ==========================================
# ۳. مدیریت چرخش کلیدهای جمینای، تایم‌اوت و مدل پشتیبان (Fallback)
# ==========================================

class GeminiManager:
    def __init__(
        self,
        api_keys: list[str],
        model_name: str,
        fallback_model_name: str = "",
    ) -> None:
        self.api_keys = api_keys
        self.model_name = model_name
        self.fallback_model_name = fallback_model_name
        self._current_index = 0
        self._clients = [genai.Client(api_key=key) for key in api_keys]

    def _get_client(self) -> tuple[int, genai.Client]:
        idx = self._current_index % len(self._clients)
        return idx, self._clients[idx]

    def _rotate_key(self) -> None:
        if len(self._clients) > 1:
            self._current_index = (self._current_index + 1) % len(self._clients)
            logger.warning(f"چرخش کلید Gemini API به کلید شماره {self._current_index + 1}")

    async def _generate_structured(
        self,
        contents: list,
        schema: type[BaseModel],
        temperature: float = 0.1,
    ):
        """
        ارسال درخواست به جمینای با تایم‌اوت ۲۵ ثانیه‌ای، چرخش کلیدها
        و سوئیچ خودکار به مدل پشتیبان هنگام شلوغی سرور، خطای داخلی یا تایم‌اوت.
        """
        last_error: Exception | None = None
        active_model = self.model_name

        for attempt in range(1, MAX_RETRY_ATTEMPTS + 1):
            idx, client = self._get_client()
            try:
                response = await asyncio.wait_for(
                    client.aio.models.generate_content(
                        model=active_model,
                        contents=contents,
                        config=types.GenerateContentConfig(
                            response_mime_type="application/json",
                            response_schema=schema,
                            temperature=temperature,
                            safety_settings=_SAFETY_SETTINGS,
                        ),
                    ),
                    timeout=REQUEST_TIMEOUT_SECONDS,
                )
                raw_json = getattr(response, "text", None)
                if raw_json:
                    data = json.loads(raw_json)
                    return schema.model_validate(data)
                raise ValueError("پاسخ خالی از Gemini دریافت شد.")
            except Exception as e:
                last_error = e
                is_timeout = isinstance(e, asyncio.TimeoutError)
                err_upper = str(e).upper()
                should_fallback = is_timeout or any(
                    token in err_upper
                    for token in (
                        "503",
                        "UNAVAILABLE",
                        "429",
                        "RESOURCE_EXHAUSTED",
                        "DEADLINE_EXCEEDED",
                        "500",
                        "INTERNAL",
                        "404",
                        "NOT_FOUND",
                    )
                )

                err_desc = f"تایم‌اوت پس از {REQUEST_TIMEOUT_SECONDS:.0f} ثانیه" if is_timeout else str(e)
                logger.warning(
                    f"خطا در کلید شماره {idx + 1} با مدل {active_model} "
                    f"(تلاش {attempt}/{MAX_RETRY_ATTEMPTS}): {err_desc}"
                )

                if attempt < MAX_RETRY_ATTEMPTS:
                    # سوئیچ فوری به مدل پشتیبان در صورت شلوغی، خطا یا تایم‌اوت مدل اصلی
                    if (
                        should_fallback
                        and active_model == self.model_name
                        and self.fallback_model_name
                        and self.fallback_model_name != self.model_name
                    ):
                        active_model = self.fallback_model_name
                        logger.warning(
                            f"مدل اصلی ({self.model_name}) شلوغ یا ناموفق بود؛ "
                            f"سوئیچ خودکار به مدل پشتیبان ({active_model})..."
                        )
                        await asyncio.sleep(1.0)
                        continue

                    self._rotate_key()
                    logger.info(f"صبر به مدت {RETRY_DELAY_SECONDS:.0f} ثانیه قبل از تلاش مجدد...")
                    await asyncio.sleep(RETRY_DELAY_SECONDS)

        raise RuntimeError(
            f"پس از {MAX_RETRY_ATTEMPTS} بار تلاش، درخواست Gemini API ناموفق ماند. آخرین خطا: {last_error}"
        )


# ساخت یک نمونه سراسری برای استفاده در کل پروژه
_gemini = GeminiManager(
    api_keys=GEMINI_API_KEYS,
    model_name=GEMINI_MODEL_NAME,
    fallback_model_name=GEMINI_FALLBACK_MODEL_NAME,
)


# ==========================================
# ۴. توابع اصلی سرویس هوش مصنوعی
# ==========================================

async def analyze_image_watermark(image_path: Path) -> ImageWatermarkResult:
    """
    بررسی تصویر برای تشخیص واترمارک، تفکیک خبرگزاری‌های رسمی و استخراج مختصات کادر.
    """
    if not image_path.exists():
        logger.error(f"فایل تصویر برای بررسی واترمارک یافت نشد: {image_path}")
        return ImageWatermarkResult(has_watermark=False, is_official_agency=False, api_failed=True)

    agencies_str = "، ".join(ALLOWED_NEWS_AGENCIES)
    prompt = f"""
تصویر ارسالی را با دقت بررسی کن تا ببینی آیا روی آن واترمارک، لوگوی کانال تلگرامی، آیدی (@...) یا برچسب متنی تبلیغاتی درج شده است یا خیر.

قوانین مهم:
1. خبرگزاری‌های رسمی، رسانه‌های معتبر ورزشی و باشگاه پرسپولیس مجاز هستند و نباید پوشانده شوند. لیست منابع مجاز:
[{agencies_str}]
2. اگر واترمارک متعلق به یکی از خبرگزاری‌های رسمی بالا یا لوگوهای رسمی تلویزیون/فدراسیون/باشگاه پرسپولیس است، مقدار is_official_agency را true بگذار و box_2d را خالی برگردان.
3. اگر واترمارک یا آیدی متعلق به یک کانال هواداری یا پیج غیررسمی است، مقدار has_watermark را true و is_official_agency را false بگذار و مختصات دقیق کادر دور آن واترمارک را در فیلد box_2d به صورت [ymin, xmin, ymax, xmax] در بازه 0 تا 1000 مشخص کن (کادر کمی حاشیه امن داشته باشد تا تمام متن/لوگوی رقیب را بپوشاند).
4. اگر هیچ واترمارکی روی عکس نیست، has_watermark را false بگذار.
""".strip()

    try:
        image_bytes = await asyncio.to_thread(image_path.read_bytes)
        image_part = types.Part.from_bytes(data=image_bytes, mime_type=_guess_mime_type(image_path))

        result: ImageWatermarkResult = await _gemini._generate_structured(
            contents=[image_part, prompt],
            schema=ImageWatermarkResult,
            temperature=0.1,
        )
        result.box_2d = _sanitize_box_2d(result.box_2d)
        result.api_failed = False
        return result
    except Exception as e:
        logger.error(f"شکست نهایی در تحلیل واترمارک تصویر {image_path.name}: {e}")
        return ImageWatermarkResult(has_watermark=False, is_official_agency=False, api_failed=True)


async def analyze_video_frames_watermark(frame_paths: list[Path]) -> VideoWatermarkResult:
    """
    بررسی ۳ فریم از ابتدا، وسط و انتهای ویدیو برای تشخیص واترمارک کانال هواداری و ثابت یا متحرک بودن آن.
    """
    valid_frames = [fp for fp in frame_paths if fp.exists()]
    if not valid_frames:
        logger.error("هیچ فریم معتبری برای تحلیل واترمارک ویدیو وجود ندارد.")
        return VideoWatermarkResult(
            has_fan_watermark=False, is_official_agency=False, is_moving=False, api_failed=True
        )

    agencies_str = "، ".join(ALLOWED_NEWS_AGENCIES)
    prompt = f"""
این تصاویر، فریم‌های متوالی (ابتدا، وسط و انتها) از یک ویدیوی ورزشی هستند. آن‌ها را با هم مقایسه کن:

قوانین مهم:
1. خبرگزاری‌های رسمی، شبکه‌های تلویزیونی (مثل شبکه ۳، ورزش) و منابع مجاز زیر مجاز هستند:
[{agencies_str}]
اگر فقط لوگوی این منابع رسمی دیده می‌شود، has_fan_watermark را false و is_official_agency را true بگذار.
2. اگر واترمارک یا آیدی متعلق به یک کانال هواداری/غیررسمی روی ویدیو است:
   - بررسی کن که آیا جای این واترمارک در فریم‌ها جابه‌جا شده، شناور است یا تغییر شکل می‌دهد؟ اگر بله، is_moving را true بگذار.
   - اگر جای واترمارک کانال هواداری در تمام فریم‌ها کاملاً ثابت و در یک نقطه است، is_moving را false بگذار و مختصات دقیق آن را در box_2d به صورت [ymin, xmin, ymax, xmax] در بازه 0 تا 1000 برگردان.
3. اگر هیچ واترمارک غیررسمی وجود ندارد، has_fan_watermark را false بگذار.
""".strip()

    try:
        contents: list = []
        for fp in valid_frames:
            frame_bytes = await asyncio.to_thread(fp.read_bytes)
            contents.append(types.Part.from_bytes(data=frame_bytes, mime_type=_guess_mime_type(fp)))
        contents.append(prompt)

        result: VideoWatermarkResult = await _gemini._generate_structured(
            contents=contents,
            schema=VideoWatermarkResult,
            temperature=0.1,
        )
        result.box_2d = _sanitize_box_2d(result.box_2d)
        result.api_failed = False
        return result
    except Exception as e:
        logger.error(f"شکست نهایی در تحلیل واترمارک فریم‌های ویدیو: {e}")
        return VideoWatermarkResult(
            has_fan_watermark=False, is_official_agency=False, is_moving=False, api_failed=True
        )


async def process_post_text_with_ai(new_text: str, recent_records: list[dict]) -> TextProcessingResult:
    """
    پردازش هوشمند متن پست با جمینای در یک تماس واحد:
    ۱. تشخیص پست‌های تبلیغاتی (با استثنا کردن خرید بلیت بازی‌های پرسپولیس)
    ۲. مقایسه معنایی با اخبار اخیر (با تفکیک هوشمند مصاحبه‌های سریالی و نشست‌های خبری)
    ۳. تشخیص نوع متن: اگر خبر رسمی/فهرست/نقل‌قول باشد دست نخورده می‌ماند؛
       فقط اگر کپشن شخصی ادمین مبدا باشد، با حفظ القاب هواداری، الفاظ تند، ایموجی‌های به‌جا و نام منبع خبری بازنویسی می‌شود.
    """
    clean_input = (new_text or "").strip()
    if not clean_input:
        return TextProcessingResult(
            is_advertisement=False,
            is_duplicate=False,
            was_rewritten=False,
            rewritten_text="",
            api_failed=False,
        )

    history_lines: list[str] = []
    for idx, rec in enumerate(recent_records, start=1):
        summary = (rec.get("text_summary") or "").strip()
        if summary:
            history_lines.append(f"{idx}. {summary}")

    history_block = "\n".join(history_lines) if history_lines else "هنوز خبری ثبت نشده است."
    history_count = len(history_lines)

    prompt = f"""
تو مدیر محتوای هوشمند و حرفه‌ای یک کانال هواداری پرشور و کل‌کل‌محور باشگاه پرسپولیس در تلگرام هستی.
پست ورودی زیر را بررسی کن و دقیقاً بر اساس ۳ مرحله زیر عمل کن:

### مرحله ۱: تشخیص تبلیغات (is_advertisement)
- بررسی کن آیا این پست یک تبلیغ تجاری، تبادل کانال، معرفی اپلیکیشن/فروشگاه/ارز دیجیتال/شرط‌بندی/وام، یا محتوای کاملاً غیرمرتبط با فوتبال و ورزش است؟
- استثناهای بسیار مهم (این موارد تبلیغ نیستند و باید منتشر شوند):
  1. اطلاعیه‌های فروش بلیت مسابقات پرسپولیس و لینک سامانه‌های رسمی بلیت‌فروشی فوتبال (مثل footballeticket.ir، gishe3 و...).
  2. اطلاعیه‌های رسمی باشگاه پرسپولیس یا اسپانسر رسمی باشگاه درباره تیم و هواداران.
- اگر پست تبلیغاتی بود، مقدار is_advertisement را true بگذار، دلیل آن را در ad_reason بنویس و مراحل بعدی را انجام نده.

### مرحله ۲: بررسی تکراری بودن با {history_count} خبر اخیر (is_duplicate)
- اگر پست تبلیغاتی نیست، آن را با لیست خبرهای منتشرشده اخیر مقایسه کن:
[{history_block}]
- اگر دقیقاً همین خبر، همین نقل‌قول، همین مصدومیت، همین حکم یا همین اتفاق قبلاً در لیست بالا آمده است (حتی اگر با کلمات متفاوت یا از کانال دیگری باشد)، مقدار is_duplicate را true بگذار و علت را در duplicate_reason بنویس.
- **استثنای بسیار مهم برای مصاحبه‌ها و نشست‌های خبری سریالی:** اگر یک مربی، بازیکن یا مدیر در یک نشست خبری یا مصاحبه چند بخش مختلف دارد و این پست **بخش جدید، صحبت تازه یا زاویه جدیدی** از همان مصاحبه است (یعنی دقیقاً همان جمله قبلی تکرار نشده)، **مطلقاً آن را تکراری ندان** و is_duplicate را false بگذار!

### مرحله ۳: تصمیم‌گیری درباره تغییر جمله‌بندی یا حفظ عین متن (was_rewritten و rewritten_text)
با دقت تشخیص بده که متن ورودی جزو کدام دسته است:

**دسته اول: متون خبری استاندارد، رسمی، نقل‌قول مصاحبه، ترکیب تیم، جدول یا لیست اسامی بازیکنان**
- اگر متن یک خبر عادی و عمومی است (مثلاً خبر مصدومیت، ساعت بازی، نقل‌قول از مربی/بازیکن، اطلاعیه باشگاه، یا لیست اسامی بازیکنان و ترکیب تیم):
  - مطلقاً کلمات، جملات و اسامی بازیکنان را تغییر نده!
  - ایموجی‌های موجود در متن را حفظ کن (و اگر متن اصلاً هیچ ایموجی‌ای نداشت، فقط ۱ ایموجی خبری و خنثی مثل 🚨 یا ⚽️ در ابتدای خبر بگذار).
  - مقدار was_rewritten را false بگذار و متن را در rewritten_text برگردان.

**دسته دوم: کپشن‌های شخصی ادمین کانال مبدا (کری‌خوانی، کل‌کل هواداری، عصبانیت یا واکنش احساسی)**
- فقط زمانی که مشخص است ادمین کانال مبدا با ادبیات و جمله‌بندی شخصی خودش چیزی نوشته (مثلاً کری‌خوانی علیه رقیب، طعنه، عصبانیت از داوری یا واکنش تند هواداری) و کپی کردن عین جمله تابلو است:
  1. ساختار جمله‌بندی و چیدمان کلمات را به‌صورت طبیعی و حرفه‌ای تغییر بده تا مشخص نباشد متن مستقیماً از کانال دیگری کپی شده است.
  2. **ممنوعیت مطلق سانسور و اداری‌نویسی:** این متن متعلق به فضای کل‌کل و کری‌خوانی هواداری فوتبال است. به هیچ عنوان متن را اداری، خشک یا مودب نکن! هیچ‌یک از القاب هواداری تیم‌های رقیب (مثل کیسه، طویله، شله‌زرد، سوراختور، گاوآهن و امثال آن) یا الفاظ تند، فحش‌ها و کلیدواژه‌های احساسی متن اصلی را حذف، تلطیف یا سانسور نکن؛ عین همان واژه‌ها و شدت لحن را نگه دار و فقط ساختار جمله را عوض کن.
  3. اگر متن ترکیبی است (مثلاً اولش نقل‌قول رسمی است و آخرش نظر ادمین مبدا)، فقط بخش نظر ادمین را بازنویسی کن و نقل‌قول رسمی را دست‌نخورده بگذار.
  4. اسامی بازیکنان، مربیان، اعداد، زمان‌ها و لینک‌های رسمی خرید بلیت را مطلقاً تغییر نده.
  5. مقدار was_rewritten را true بگذار.

### قوانین دقیق و حیاتی ایموجی‌ها (بسیار مهم):
1. ایموجی در متن لازم است تا پست خشک نباشد، اما **به‌هیچ‌وجه ایموجی ضایع، بچگانه یا نامرتبط نگذار!**
2. **تطابق دقیق با حس کانال پرسپولیس:**
   - خبرهای رسمی، ترکیب و فوری: 🚨، ⚽️، 🏟، 📋
   - خبرهای خوب و هیجانی به نفع پرسپولیس: 🔥، ❤️، ✅، 👏
   - خبرهای بد، مصدومیت، محرومیت یا اعتراض به داوری علیه پرسپولیس: ❌، ⚠️، 😡 (هرگز روی خبر بد علیه پرسپولیس یا خبر خشک اداری ایموجی 🔥 نگذار!)
   - کری‌خوانی و کل‌کل علیه تیم‌های رقیب (یا باخت/حاشیه رقیب): 😂، 🤣، 👀 (هرگز برای حاشیه یا شکست رقیب ایموجی گریه 😭 یا 😢 نگذار!)
3. **اصلاح ایموجی‌های پرمیوم تلگرام:** اگر در متن ورودی کاراکتر یا نماد عجیب و نامرتبطی که جایگزین ایموجی پرمیوم تلگرام بوده دیدی، آن را با ایموجی معمولی و مرتبط با متن جایگزین کن.

### قوانین عمومی خروجی rewritten_text:
1. **حفظ همیشگی نام خبرگزاری و روزنامه در انتهای کپشن:** اگر در انتهای متن یا کپشن نام یک خبرگزاری، سایت یا روزنامه نوشته شده است (مثل: فارس، تسنیم، ایسنا، مهر، ایرنا، ورزش سه، خبرورزشی، گل، فوتبال ۳۶۰ و...)، حتماً آن نام را در انتهای متن حفظ کن و هرگز حذفش نکن! فقط آیدی‌های تلگرامی (@...) و لینک‌های تلگرام حذف شوند.
2. **ممنوعیت دایره قرمز در انتهای متن:** هرگز در پایان متن از ایموجی دایره قرمز (🔴) استفاده نکن (چون امضای کانال به صورت خودکار 🔴 در زیر متن قرار می‌دهد).
3. **حفظ پاراگراف‌بندی و خط‌فاصله‌ها:** ساختار خطوط، پاراگراف‌بندی و خط‌فاصله‌های (اینترهای) بین تیتر و متن اصلی را حتماً حفظ کن تا متن خوانا باشد و جملات به هم نچسبند.
4. فقط و فقط خودِ متن نهایی را بنویس و هیچ مقدمه یا توضیح اضافه‌ای اول یا آخر آن نگذار.

متن پست ورودی:
\"\"\"{clean_input}\"\"\"
""".strip()

    try:
        result: TextProcessingResult = await _gemini._generate_structured(
            contents=[prompt],
            schema=TextProcessingResult,
            temperature=0.3,
        )
        if not result.is_advertisement and not result.is_duplicate and not result.rewritten_text.strip():
            result.rewritten_text = clean_input
            result.was_rewritten = False

        if result.rewritten_text:
            result.rewritten_text = _sanitize_model_text(result.rewritten_text)

        result.api_failed = False
        return result
    except Exception as e:
        logger.error(f"شکست نهایی در پردازش متنی پست با جمینای: {e}")
        return TextProcessingResult(
            is_advertisement=False,
            is_duplicate=False,
            was_rewritten=False,
            rewritten_text="",
            api_failed=True,
        )


async def check_duplicate_news(new_text: str, recent_records: list[dict]) -> DuplicateCheckResult:
    """
    تابع سازگار قبلی برای مقایسه معنایی خبر جدید با لیست خبرهای منتشرشده اخیر.
    """
    res = await process_post_text_with_ai(new_text=new_text, recent_records=recent_records)
    return DuplicateCheckResult(
        is_duplicate=res.is_duplicate,
        reason=res.duplicate_reason,
    )

    