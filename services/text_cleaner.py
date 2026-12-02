import logging
import re
from config.settings import (
    AD_BLOCK_KEYWORDS,
    ALLOWED_NEWS_AGENCIES,
    CHANNEL_SIGNATURE,
    TARGET_CHANNEL_USERNAME,
)

logger = logging.getLogger(__name__)

# کاراکترهای نامرئی که برخی کانال‌ها برای دور زدن ربات‌ها داخل آیدی قرار می‌دهند
_INVISIBLE_CHARS_PATTERN = re.compile(r"[\u200b\u200d\u200e\u200f\ufeff]")
# نیم‌فاصله چسبیده به @ (مثل @‌username)
_AT_ZWNJ_PATTERN = re.compile(r"@\u200c+")

# الگوی ضددورزدن یوزرنیم تلگرام (حتی اگر به متن فارسی چسبیده باشد، اما ایمیل‌ها را خراب نمی‌کند)
_MENTION_PATTERN = re.compile(r"(?<![A-Za-z0-9_])@[A-Za-z][A-Za-z0-9_]{3,31}(?![A-Za-z0-9_])")

# الگوی شناسایی لینک‌های تلگرام (عمومی، خصوصی، ربات‌ها و لینک پست‌ها)
_TG_LINK_PATTERN = re.compile(
    r"(?:https?://)?(?:www\.)?(?:t\.me|telegram\.me|telegram\.dog)/[^\s\)\]\}<>\"']+",
    re.IGNORECASE,
)

# الگوی شناسایی لینک‌های وب (http / https)
_WEB_URL_PATTERN = re.compile(r"https?://[^\s\)\]\}<>\"']+", re.IGNORECASE)

# الگوی شناسایی لینک ربات‌های تبلیغاتی/کلیکی تلگرام (?start= یا ?startapp=)
_TG_BOT_REF_PATTERN = re.compile(
    r"(?:t\.me|telegram\.me|telegram\.dog)/[A-Za-z0-9_]+bot\?(?:start|startapp)=",
    re.IGNORECASE,
)

# الگوی شناسایی شماره موبایل ایران یا شماره کارت بانکی در پست‌های تبلیغاتی
_PHONE_OR_CARD_PATTERN = re.compile(
    r"(?:\b09\d{9}\b|\b\+989\d{9}\b|\b\d{4}[\s\-]?\d{4}[\s\-]?\d{4}[\s\-]?\d{4}\b)"
)

# کاراکترها و ایموجی‌های تزئینی که دقیقاً قبل از یک آیدی/لینک حذف‌شده جا می‌مانند
_TRAILING_NOISE_AFTER_REMOVAL = re.compile(
    r"(?:🆔|🔴|⚪️|⚫️|🔺|🔻|📌|📎|📣|📢|🔗|👉|👈|◀️|▶️|•|\||:|؛|-|–|—|\s)+$"
)

# خطوط تبلیغاتی خالص که پس از حذف لینک یا آیدی بی‌معنی می‌شوند
_PROMO_LINE_PATTERN = re.compile(
    r"^\s*(?:عضویت\s+در\s+کانال|لینک\s+کانال|لینک\s+ورود|کانال\s+(?:رسمی\s+)?هواداران|"
    r"اخبار\s+لحظه‌ای\s+پرسپولیس|منبع\s+خبر|منبع|مشاهده\s+در\s+کانال)\s*[:؛\-]?\s*$",
    re.IGNORECASE,
)


def _normalize_hidden_chars(text: str) -> str:
    """حذف کاراکترهای نامرئی ضدربات بدون آسیب زدن به نیم‌فاصله‌های استاندارد فارسی."""
    text = _INVISIBLE_CHARS_PATTERN.sub("", text)
    text = _AT_ZWNJ_PATTERN.sub("@", text)
    return text


def is_obvious_advertisement(raw_text: str | None) -> tuple[bool, str]:
    """
    تشخیص سریع و قطعی پست‌های تبلیغاتی بدون مصرف سهمیه هوش مصنوعی.
    خروجی: (آیا_تبلیغ_است, دلیل_تشخیص)
    """
    if not raw_text or not raw_text.strip():
        return False, ""

    normalized = _normalize_hidden_chars(raw_text)
    lowered = normalized.lower()

    # ۱. بررسی کلیدواژه‌های قطعی تبلیغاتی
    for kw in AD_BLOCK_KEYWORDS:
        if kw.lower() in lowered:
            return True, f"وجود عبارت تبلیغاتی «{kw}»"

    # ۲. بررسی شماره موبایل یا شماره کارت بانکی در متن
    if _PHONE_OR_CARD_PATTERN.search(normalized):
        return True, "وجود شماره تماس یا شماره کارت تبلیغاتی"

    # ۳. بررسی لینک ربات‌های تبلیغاتی/رفرال تلگرام
    if _TG_BOT_REF_PATTERN.search(normalized):
        return True, "وجود لینک ربات تبلیغاتی تلگرام"

    # ۴. بررسی وجود بیش از ۲ یوزرنیم متفاوت در متن (نشانه تبادل لیستی یا تبلیغ گسترده)
    mentions = {m.lower() for m in _MENTION_PATTERN.findall(normalized)}
    mentions.discard(TARGET_CHANNEL_USERNAME.lower())
    if len(mentions) >= 3:
        return True, f"تبادل یا تبلیغ چندکاناله ({len(mentions)} آیدی مختلف)"

    # ۵. بررسی لینک‌های وب خارجی (به جز لینک‌های تلگرام و سایت‌های خبری رسمی مجاز)
    web_urls = _WEB_URL_PATTERN.findall(normalized)
    target_slug = TARGET_CHANNEL_USERNAME.lower().lstrip("@")
    for url in web_urls:
        u_low = url.lower()
        if any(dom in u_low for dom in ("t.me/", "telegram.me/", "telegram.dog/", target_slug)):
            continue
        if any(agency.lower() in u_low for agency in ALLOWED_NEWS_AGENCIES if agency.isascii()):
            continue
        return True, "وجود لینک وب خارجی تبلیغاتی"

    return False, ""


def clean_and_sign_text(raw_text: str | None, is_caption: bool = False) -> str:
    """
    پاک‌سازی کامل متن یا کپشن از آیدی‌ها و لینک‌های کانال‌های دیگر و درج امضای کانال مقصد.

    :param raw_text: متن یا کپشن خام (یا بازنویسی‌شده توسط هوش مصنوعی)
    :param is_caption: اگر True باشد، محدودیت ۱۰۲۴ کاراکتر تلگرام برای کپشن رسانه اعمال می‌شود
    :return: متن تمیز و آماده انتشار با امضای 🔴 @rasad_perspolis
    """
    if not raw_text or not raw_text.strip():
        return CHANNEL_SIGNATURE

    normalized_text = _normalize_hidden_chars(raw_text)
    target_lower = TARGET_CHANNEL_USERNAME.lower()
    target_slug = target_lower.lstrip("@")
    cleaned_lines: list[str] = []

    for line in normalized_text.splitlines():
        removed_something = False

        # ۱. حذف لینک‌های تلگرام (به جز لینک کانال خودمان)
        def _replace_link(match: re.Match) -> str:
            nonlocal removed_something
            url = match.group(0)
            if target_slug in url.lower():
                return url
            removed_something = True
            return ""

        line = _TG_LINK_PATTERN.sub(_replace_link, line)

        # ۲. حذف تمام یوزرنیم‌های @ (به جز یوزرنیم کانال خودمان)
        def _replace_mention(match: re.Match) -> str:
            nonlocal removed_something
            mention = match.group(0)
            if mention.lower() == target_lower:
                return mention
            removed_something = True
            return ""

        line = _MENTION_PATTERN.sub(_replace_mention, line)

        # ۳. فقط اگر در این خط آیدی یا لینکی حذف شده، ایموجی‌ها و علائم چسبیده به آن را پاک کن
        if removed_something:
            line = _TRAILING_NOISE_AFTER_REMOVAL.sub("", line)

        line = line.strip()

        # ۴. حذف خطوطی که فقط یک عبارت تبلیغاتی برای عضویت بوده‌اند
        if not line or _PROMO_LINE_PATTERN.match(line):
            cleaned_lines.append("")
            continue

        cleaned_lines.append(line)

    # بازسازی متن و یکدست‌سازی فاصله خطوط
    body = "\n".join(cleaned_lines).strip()
    body = re.sub(r"\n{3,}", "\n\n", body)

    if not body:
        return CHANNEL_SIGNATURE

    # جلوگیری از تکرار امضای کانال خودمان اگر از قبل در انتهای متن وجود داشته باشد
    if body.endswith(CHANNEL_SIGNATURE):
        final_text = body
    elif body.endswith(TARGET_CHANNEL_USERNAME):
        trimmed = body[: -len(TARGET_CHANNEL_USERNAME)].rstrip()
        final_text = f"{trimmed}\n\n{CHANNEL_SIGNATURE}" if trimmed else CHANNEL_SIGNATURE
    else:
        final_text = f"{body}\n\n{CHANNEL_SIGNATURE}"

    # اعمال محدودیت طول مجاز تلگرام با برش هوشمند در مرز کلمات (بدون نصف شدن کلمه)
    max_len = 1024 if is_caption else 4096
    if len(final_text) > max_len:
        reserve = len(CHANNEL_SIGNATURE) + 6  # فضا برای "...\n\n🔴 @rasad_perspolis"
        allowed_body_len = max(10, max_len - reserve)
        cut_part = body[:allowed_body_len]
        if " " in cut_part:
            cut_part = cut_part.rsplit(" ", 1)[0]
        truncated_body = cut_part.rstrip(" \n،؛:.-")
        final_text = f"{truncated_body}...\n\n{CHANNEL_SIGNATURE}"

    return final_text


def extract_clean_summary(raw_text: str | None, max_chars: int = 350) -> str:
    """
    استخراج خلاصه متن خالص (بدون آیدی، لینک و کاراکترهای مخفی) برای مقایسه خبرهای تکراری.
    """
    if not raw_text:
        return ""
    text = _normalize_hidden_chars(raw_text)
    text = _TG_LINK_PATTERN.sub("", text)
    text = _MENTION_PATTERN.sub("", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:max_chars]

