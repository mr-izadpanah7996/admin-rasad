import asyncio
from collections import OrderedDict
import html
import logging
import random
import re
import uuid
from pathlib import Path
from telethon import events
from telethon.errors import ChatForwardsRestrictedError
from telethon.tl.functions.messages import SendMultiMediaRequest
from telethon.tl.types import (
    DocumentAttributeVideo,
    InputMediaUploadedDocument,
    InputMediaUploadedPhoto,
    InputSingleMedia,
    Message,
    MessageMediaPoll,
    ReplyInlineMarkup,
)
from config.settings import (
    ALLOWED_NEWS_AGENCIES,
    STAGING_GROUP_ID,
    TARGET_CHANNEL_ID,
    TEMP_DIR,
)
from database.db import (
    add_published_record,
    get_duplicate_check_limit,
    get_recent_media_phashes,
    get_recent_published_records,
    get_source_channel_ids,
    is_bot_active,
    log_daily_stat,
    normalize_channel_id,
)
from services.gemini_service import (
    analyze_image_watermark,
    analyze_video_frames_watermark,
    process_post_text_with_ai,
)
from services.media_processor import (
    _get_video_info,
    cleanup_temp_files,
    compute_image_phash,
    extract_video_frames,
    generate_video_thumbnail,
    is_duplicate_phash,
    replace_image_watermark,
    replace_video_watermark,
)
from services.text_cleaner import (
    _MENTION_PATTERN,
    _TG_LINK_PATTERN,
    _normalize_hidden_chars,
    clean_and_sign_text,
    extract_clean_summary,
    is_obvious_advertisement,
)
from telethon_worker.client import telethon_client

logger = logging.getLogger(__name__)

# پردازش نوبتی پست‌ها برای جلوگیری از Race Condition در ضدتکرار و حفظ منابع سرور
_PROCESSING_SEMAPHORE = asyncio.Semaphore(1)

# کش سریع در حافظه برای جلوگیری از پردازش دوباره پیام‌ها یا آلبوم‌های تکراری در تلگرام
_SEEN_EVENT_KEYS: OrderedDict[str, bool] = OrderedDict()
_MAX_SEEN_CACHE_SIZE: int = 500

# حداقل طول متن کپشن برای اعتماد به تاییدیه جمینای در ویدیوهای نشست خبری سریالی
_MIN_TEXT_LEN_FOR_SERIAL_VIDEO: int = 25


def _mark_and_check_already_seen(chat_id: int, messages: list[Message]) -> bool:
    """
    بررسی اینکه آیا این پیام یا گروه آلبوم قبلاً در حافظه پردازش شده است یا خیر.
    اگر جدید باشد ثبت می‌کند و False برمی‌گرداند؛ اگر قبلاً دیده شده باشد True برمی‌گرداند.
    """
    keys: list[str] = []
    for m in messages:
        gid = getattr(m, "grouped_id", None)
        if gid is not None:
            keys.append(f"grp:{chat_id}:{gid}")
        keys.append(f"msg:{chat_id}:{m.id}")

    if any(k in _SEEN_EVENT_KEYS for k in keys):
        return True

    for k in keys:
        _SEEN_EVENT_KEYS[k] = True
    while len(_SEEN_EVENT_KEYS) > _MAX_SEEN_CACHE_SIZE:
        _SEEN_EVENT_KEYS.popitem(last=False)

    return False


def _is_poll_or_quiz_message(msg: Message) -> bool:
    """تشخیص اینکه پیام از نوع نظرسنجی (Poll) یا کوییز (Quiz) است."""
    if getattr(msg, "poll", None) is not None:
        return True
    if isinstance(getattr(msg, "media", None), MessageMediaPoll):
        return True
    return False


def _is_video_message(msg: Message) -> bool:
    """تشخیص اینکه پیام دارای فایل ویدیویی است (نه گیف کوتاه بی‌صدا و نه استیکر)."""
    if not msg.media or not msg.file:
        return False
    mime = getattr(msg.file, "mime_type", "") or ""
    if mime.startswith("video/"):
        if getattr(msg, "gif", False):
            return False
        return True
    return False


def _is_photo_message(msg: Message) -> bool:
    """تشخیص اینکه پیام دارای تصویر (Photo یا فایل عکس) است."""
    if msg.photo:
        return True
    if msg.file:
        mime = getattr(msg.file, "mime_type", "") or ""
        if mime.startswith("image/") and not mime.endswith("webp"):
            return True
    return False


def _has_promotional_inline_buttons(ordered_messages: list[Message]) -> tuple[bool, str]:
    """بررسی دکمه‌های شیشه‌ای زیر پست برای شناسایی بنرهای تبلیغاتی لینک‌دار (به جز خرید بلیت)."""
    allowed_domains = tuple(a.lower() for a in ALLOWED_NEWS_AGENCIES if a.isascii())
    for msg in ordered_messages:
        markup = getattr(msg, "reply_markup", None)
        if isinstance(markup, ReplyInlineMarkup):
            for row in markup.rows:
                for btn in row.buttons:
                    btn_url = getattr(btn, "url", None)
                    if btn_url:
                        u_low = str(btn_url).lower()
                        if any(dom in u_low for dom in allowed_domains):
                            continue
                        btn_text = getattr(btn, "text", "لینک")
                        return True, f"وجود دکمه شیشه‌ای تبلیغاتی ({btn_text})"
    return False, ""


def _extract_combined_raw_text(ordered_messages: list[Message]) -> str:
    """استخراج و ترکیب هوشمند متن از تمام پیام‌ها/اسلایدهای یک پست بدون تکرار."""
    parts: list[str] = []
    seen: set[str] = set()
    for m in ordered_messages:
        txt = (m.raw_text or "").strip()
        if txt and txt not in seen:
            seen.add(txt)
            parts.append(txt)
    return "\n\n".join(parts)


def _prepare_full_text_for_ai(raw_text: str) -> str:
    """
    پاک‌سازی آیدی‌ها و لینک‌های کانال مبدا از کل متن بدون برش کاراکترها،
    تا هوش مصنوعی کل خبر را کامل دریافت و بررسی کند.
    """
    if not raw_text:
        return ""
    text = _normalize_hidden_chars(raw_text)
    text = _TG_LINK_PATTERN.sub("", text)
    text = _MENTION_PATTERN.sub("", text)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    return text


async def _forward_to_staging(messages: list[Message]) -> int | None:
    """
    ارسال نسخه خام پست (تکی یا اسلایدی/آلبومی) به گروه واسط
    و برگرداندن شناسه پیام فورواردشده برای ارسال گزارش وضعیت در پاسخ به آن.
    """
    try:
        norm_staging = normalize_channel_id(STAGING_GROUP_ID)
        ordered_msgs = sorted(messages, key=lambda m: m.id)
        forwarded = await telethon_client.forward_messages(
            entity=norm_staging,
            messages=[m.id for m in ordered_msgs],
            from_peer=ordered_msgs[0].peer_id,
        )
        if isinstance(forwarded, list) and forwarded:
            return forwarded[0].id
        if forwarded and hasattr(forwarded, "id"):
            return forwarded.id
        return None
    except ChatForwardsRestrictedError:
        logger.info("کانال مبدا فوروارد مستقیم را قفل کرده است؛ ارسال اطلاعیه متنی در گروه واسط.")
        try:
            norm_staging = normalize_channel_id(STAGING_GROUP_ID)
            fallback_msg = await telethon_client.send_message(
                entity=norm_staging,
                message="🔒 <i>یک پست جدید از کانال مبدا (دارای محدودیت فوروارد) دریافت شد و در حال بررسی است...</i>",
                parse_mode="html",
            )
            return fallback_msg.id
        except Exception:
            return None
    except Exception as e:
        logger.warning(f"خطا در ارسال پست به گروه واسط: {e}")
        return None


async def _reply_in_staging(reply_to_msg_id: int | None, status_html: str) -> None:
    """ارسال گزارش زنده نتیجه پردازش در پاسخ (Reply) به پست داخل گروه واسط."""
    try:
        norm_staging = normalize_channel_id(STAGING_GROUP_ID)
        await telethon_client.send_message(
            entity=norm_staging,
            message=status_html,
            reply_to=reply_to_msg_id,
            parse_mode="html",
            link_preview=False,
        )
    except Exception as e:
        logger.warning(f"خطا در ارسال گزارش وضعیت به گروه واسط: {e}")


async def _process_single_photo(
    msg: Message,
    check_limit: int,
) -> tuple[bool, Path | None, str | None, str, str, list[Path]]:
    """
    دانلود و تحلیل یک تصویر.
    خروجی: (مجاز_به_انتشار, مسیر_فایل_نهایی, مقدار_phash, وضعیت_واترمارک, دلیل_رد, لیست_فایل‌های_موقت)
    """
    temp_files: list[Path] = []
    raw_path = TEMP_DIR / f"raw_img_{uuid.uuid4().hex[:10]}.jpg"
    downloaded = await telethon_client.download_media(msg, file=str(raw_path))
    if not downloaded:
        return False, None, None, "", "خطا در دانلود تصویر از کانال مبدا", temp_files

    dl_path = Path(downloaded)
    temp_files.append(dl_path)

    # ۱. بررسی اثر انگشت تصویری (pHash) بر اساس خشاب پویا
    phash = await compute_image_phash(dl_path)
    existing_phashes = await get_recent_media_phashes(limit=check_limit)
    if is_duplicate_phash(phash, existing_phashes):
        logger.info("تصویر تکراری تشخیص داده شد (pHash). پست مسدود شد.")
        await log_daily_stat("duplicate_blocked")
        return False, None, phash, "", f"تصویر تکراری (مشابه {check_limit} پست اخیر)", temp_files

    # ۲. بررسی واترمارک با جمینای
    wm_result = await analyze_image_watermark(dl_path)
    if wm_result.api_failed:
        logger.warning("تحلیل واترمارک تصویر به دلیل خطای API ناموفق بود؛ پست برای ایمنی منتشر نشد.")
        return False, None, phash, "", "خطا در ارتباط با هوش مصنوعی برای بررسی واترمارک تصویر", temp_files

    final_path = dl_path
    wm_note = "بدون واترمارک غیررسمی"

    if wm_result.has_watermark and not wm_result.is_official_agency:
        wm_label = wm_result.detected_name or "کانال هواداری"
        if wm_result.box_2d:
            logger.info(f"واترمارک کانال هواداری شناسایی شد ({wm_label})؛ در حال جایگزینی لوگو...")
            replaced_path = await replace_image_watermark(dl_path, wm_result.box_2d)
            if replaced_path != dl_path:
                temp_files.append(replaced_path)
                final_path = replaced_path
                wm_note = f"واترمارک «{wm_label}» کاور و با لوگوی کانال جایگزین شد"
                await log_daily_stat("wm_replaced")
            else:
                return False, None, phash, "", f"خطا در کاور کردن واترمارک «{wm_label}»", temp_files
        else:
            logger.warning("واترمارک غیررسمی تشخیص داده شد ولی مختصات دقیق در دسترس نبود؛ انتشار متوقف شد.")
            return False, None, phash, "", f"واترمارک «{wm_label}» قابل کاور نبود", temp_files
    elif wm_result.is_official_agency and wm_result.detected_name:
        wm_note = f"دارای واترمارک رسمی مجاز ({wm_result.detected_name})"

    return True, final_path, phash, wm_note, "", temp_files


async def _process_single_video(
    msg: Message,
    check_limit: int,
    skip_phash_duplicate: bool = False,
) -> tuple[bool, Path | None, Path | None, str | None, str, str, list[Path]]:
    """
    دانلود و تحلیل یک ویدیو (بررسی واترمارک متحرک/ثابت، اثر انگشت فریم و ساخت تامنیل اختصاصی).
    خروجی: (مجاز_به_انتشار, مسیر_ویدیو, مسیر_تامنیل, مقدار_phash, وضعیت_واترمارک, دلیل_رد, لیست_فایل‌های_موقت)
    """
    temp_files: list[Path] = []
    raw_path = TEMP_DIR / f"raw_vid_{uuid.uuid4().hex[:10]}.mp4"
    downloaded = await telethon_client.download_media(msg, file=str(raw_path))
    if not downloaded:
        return False, None, None, None, "", "خطا در دانلود ویدیو از کانال مبدا", temp_files

    dl_path = Path(downloaded)
    temp_files.append(dl_path)

    # ۱. استخراج ۳ فریم کلیدی از ابتدا، وسط و انتهای ویدیو
    frames = await extract_video_frames(dl_path)
    temp_files.extend(frames)
    if not frames:
        logger.warning("استخراج فریم از ویدیو ناموفق بود؛ انتشار برای ایمنی متوقف شد.")
        return False, None, None, None, "", "خطا در استخراج فریم‌های ویدیو", temp_files

    # ۲. محاسبه pHash روی فریم میانی (در ویدیوهای نشست خبری که متنشان جدید تایید شده، فقط ذخیره می‌شود و بلاک نمی‌کند)
    mid_frame = frames[len(frames) // 2]
    phash = await compute_image_phash(mid_frame)
    if not skip_phash_duplicate:
        existing_phashes = await get_recent_media_phashes(limit=check_limit)
        if is_duplicate_phash(phash, existing_phashes):
            logger.info("ویدیوی تکراری تشخیص داده شد (pHash). پست مسدود شد.")
            await log_daily_stat("duplicate_blocked")
            return False, None, None, phash, "", f"ویدیوی تکراری (مشابه {check_limit} پست اخیر)", temp_files

    # ۳. بررسی واترمارک ثابت یا متحرک با جمینای
    vid_wm = await analyze_video_frames_watermark(frames)
    if vid_wm.api_failed:
        logger.warning("تحلیل واترمارک ویدیو به دلیل خطای API ناموفق بود؛ انتشار متوقف شد.")
        return False, None, None, phash, "", "خطا در ارتباط با هوش مصنوعی برای بررسی واترمارک ویدیو", temp_files

    final_vid_path = dl_path
    wm_note = "ویدیو بدون واترمارک غیررسمی"

    if vid_wm.has_fan_watermark and not vid_wm.is_official_agency:
        wm_label = vid_wm.detected_name or "کانال هواداری"
        if vid_wm.is_moving:
            logger.info(f"ویدیو دارای واترمارک متحرک کانال هواداری است ({wm_label})؛ ویدیو مسدود شد.")
            await log_daily_stat("animated_wm_blocked")
            return False, None, None, phash, "", f"ویدیو دارای واترمارک متحرک/شناور («{wm_label}») است", temp_files

        if vid_wm.box_2d:
            logger.info(f"واترمارک ثابت کانال هواداری روی ویدیو شناسایی شد ({wm_label})؛ در حال جایگزینی...")
            replaced_vid = await replace_video_watermark(dl_path, vid_wm.box_2d)
            if replaced_vid != dl_path:
                temp_files.append(replaced_vid)
                final_vid_path = replaced_vid
                await log_daily_stat("wm_replaced")
                wm_note = f"واترمارک ثابت ویدیو («{wm_label}») کاور و با لوگوی کانال جایگزین شد"
            else:
                return False, None, None, phash, "", f"خطا در کاور کردن واترمارک ویدیو («{wm_label}»)", temp_files
        else:
            logger.warning("واترمارک غیررسمی روی ویدیو دیده شد ولی مختصات دقیق به دست نیامد؛ انتشار متوقف شد.")
            return False, None, None, phash, "", f"واترمارک ویدیو («{wm_label}») قابل کاور نبود", temp_files

    elif vid_wm.is_official_agency and vid_wm.detected_name:
        wm_note = f"ویدیو دارای لوگوی رسمی مجاز ({vid_wm.detected_name})"

    # ۴. تولید تامنیل اختصاصی از ویدیوی نهایی تا تامنیل در کانال مقصد حفظ شود
    thumb_path = await generate_video_thumbnail(final_vid_path)
    if thumb_path:
        temp_files.append(thumb_path)

    return True, final_vid_path, thumb_path, phash, wm_note, "", temp_files


async def _send_slidable_album(
    target_entity: int,
    media_entries: list[tuple[Path, Path | None]],
    caption: str,
) -> None:
    """
    ارسال آلبوم چندرسانه‌ای به صورت یکپارچه و اسلایدی (Carousel) در کانال مقصد همراه با تامنیل ویدیوها.
    """
    files_only = [f for f, _ in media_entries]
    try:
        input_peer = await telethon_client.get_input_entity(target_entity)
        multi_media_items: list[InputSingleMedia] = []

        for idx, (file_path, thumb_path) in enumerate(media_entries):
            uploaded = await telethon_client.upload_file(file_path)
            is_vid = file_path.suffix.lower() in {".mp4", ".mov", ".mkv", ".avi"}

            if is_vid:
                duration, width, height = await _get_video_info(file_path)
                uploaded_thumb = (
                    await telethon_client.upload_file(thumb_path)
                    if thumb_path and thumb_path.exists()
                    else None
                )
                doc_kwargs: dict = {
                    "file": uploaded,
                    "mime_type": "video/mp4",
                    "attributes": [
                        DocumentAttributeVideo(
                            duration=max(1, int(duration)),
                            w=max(1, width),
                            h=max(1, height),
                            supports_streaming=True,
                        )
                    ],
                }
                if uploaded_thumb is not None:
                    doc_kwargs["thumb"] = uploaded_thumb
                media_obj = InputMediaUploadedDocument(**doc_kwargs)
            else:
                media_obj = InputMediaUploadedPhoto(file=uploaded)

            slide_caption = caption if idx == 0 else ""
            item_kwargs: dict = {
                "media": media_obj,
                "message": slide_caption,
            }
            if "random_id" in InputSingleMedia.__init__.__code__.co_varnames:
                item_kwargs["random_id"] = random.randrange(-(2**63), 2**63)

            multi_media_items.append(InputSingleMedia(**item_kwargs))

        request_kwargs: dict = {
            "peer": input_peer,
            "multi_media": multi_media_items,
        }
        if "show_above_text" in SendMultiMediaRequest.__init__.__code__.co_varnames:
            request_kwargs["show_above_text"] = True

        await telethon_client(SendMultiMediaRequest(**request_kwargs))

    except Exception as e:
        logger.warning(f"ارسال سطح پایین اسلایدی ناموفق بود، سوئیچ به ارسال استاندارد آلبوم: {e}")
        await telethon_client.send_file(
            entity=target_entity,
            file=files_only,
            caption=caption,
            supports_streaming=True,
            allow_cache=False,
        )


async def _handle_post_pipeline(messages: list[Message]) -> None:
    """خط لوله کامل پردازش، فیلتر نظرسنجی و تبلیغات، ضدتکرار پویا، بازنویسی هوشمند و گزارش زنده در گروه واسط."""
    async with _PROCESSING_SEMAPHORE:
        all_temp_files: list[Path] = []
        staged_msg_id: int | None = None

        try:
            ordered_messages = sorted(messages, key=lambda m: m.id)

            # خواندن مقدار زنده خشاب ضدتکرار از دیتابیس
            check_limit = await get_duplicate_check_limit()

            # ۱. ارسال نسخه خام به گروه واسط و دریافت آیدی پیام برای گزارش زنده
            staged_msg_id = await _forward_to_staging(ordered_messages)

            # ۲. مسدود کردن نظرسنجی‌ها (Polls) و کوییزها (Quizzes)
            if any(_is_poll_or_quiz_message(m) for m in ordered_messages):
                logger.info("نظرسنجی یا کوییز دریافت شد و طبق تنظیمات مسدود گردید.")
                await _reply_in_staging(
                    staged_msg_id,
                    "📊 <b>مسدود شد:</b> نظرسنجی و کوییز در کانال مقصد منتشر نمی‌شود.",
                )
                return

            # استخراج متن کامل و خلاصه متن برای مقایسه ضدتکرار
            raw_text = _extract_combined_raw_text(ordered_messages)
            full_text_for_ai = _prepare_full_text_for_ai(raw_text)
            clean_summary = extract_clean_summary(raw_text)

            # ۳. بررسی دکمه‌های شیشه‌ای تبلیغاتی و کلیدواژه‌های قطعی تبلیغات (بدون مصرف API)
            has_ad_btn, btn_reason = _has_promotional_inline_buttons(ordered_messages)
            if has_ad_btn:
                logger.info(f"پست تبلیغاتی مسدود شد | دلیل: {btn_reason}")
                await log_daily_stat("ad_blocked")
                await _reply_in_staging(
                    staged_msg_id,
                    f"📢 <b>مسدود شد (تبلیغات):</b> {html.escape(btn_reason)}",
                )
                return

            is_ad_fast, fast_ad_reason = is_obvious_advertisement(raw_text)
            if is_ad_fast:
                logger.info(f"پست تبلیغاتی مسدود شد | دلیل: {fast_ad_reason}")
                await log_daily_stat("ad_blocked")
                await _reply_in_staging(
                    staged_msg_id,
                    f"📢 <b>مسدود شد (تبلیغات):</b> {html.escape(fast_ad_reason)}",
                )
                return

            # ۴. پردازش هوشمند متن کامل با جمینای (تشخیص تبلیغ + مقایسه با خشاب پویا + بازنویسی انتخابی)
            text_for_signing = raw_text
            text_status_note = "بدون متن"
            ai_verified_new_text = False

            if full_text_for_ai:
                recent_records = await get_recent_published_records(limit=check_limit)
                ai_text_res = await process_post_text_with_ai(full_text_for_ai, recent_records)

                if ai_text_res.api_failed:
                    logger.warning("پردازش متنی جمینای ناموفق بود؛ برای جلوگیری از انتشار متن خام، پست متوقف شد.")
                    await _reply_in_staging(
                        staged_msg_id,
                        "⚠️ <b>متوقف شد:</b> خطا در ارتباط با Gemini API هنگام بررسی متن.",
                    )
                    return

                if ai_text_res.is_advertisement:
                    reason = ai_text_res.ad_reason or "محتوای تبلیغاتی یا غیرمرتبط تشخیص داده شد"
                    logger.info(f"پست تبلیغاتی توسط هوش مصنوعی مسدود شد | دلیل: {reason}")
                    await log_daily_stat("ad_blocked")
                    await _reply_in_staging(
                        staged_msg_id,
                        f"📢 <b>مسدود شد (تبلیغات):</b> {html.escape(reason)}",
                    )
                    return

                if ai_text_res.is_duplicate:
                    reason = ai_text_res.duplicate_reason or f"مشابه یکی از {check_limit} خبر اخیر"
                    logger.info(f"خبر متنی تکراری مسدود شد | دلیل: {reason}")
                    await log_daily_stat("duplicate_blocked")
                    await _reply_in_staging(
                        staged_msg_id,
                        f"♻️ <b>مسدود شد (تکراری در {check_limit} پست اخیر):</b> {html.escape(reason)}",
                    )
                    return

                # اگر متن کپشن قابل‌توجه است و جمینای آن را جدید تایید کرد (برای جلوگیری از بلاک شدن نشست‌های خبری سریالی)
                if len(full_text_for_ai) >= _MIN_TEXT_LEN_FOR_SERIAL_VIDEO:
                    ai_verified_new_text = True

                if ai_text_res.rewritten_text.strip():
                    text_for_signing = ai_text_res.rewritten_text.strip()
                    if ai_text_res.was_rewritten:
                        text_status_note = "جمله‌بندی کپشن ادمین مبدا بازنویسی شد (لحن هواداری و ایموجی‌ها حفظ شد)"
                    else:
                        text_status_note = "متن خبری/رسمی بدون تغییر منتشر شد"

            has_media = any(_is_photo_message(m) or _is_video_message(m) for m in ordered_messages)
            final_caption = clean_and_sign_text(text_for_signing, is_caption=has_media)
            norm_target = normalize_channel_id(TARGET_CHANNEL_ID)

            # ۵. حالت الف: پست فقط متنی است (بدون عکس و ویدیو)
            if not has_media:
                if not raw_text:
                    return
                await telethon_client.send_message(
                    entity=norm_target,
                    message=final_caption,
                    link_preview=False,
                )
                await add_published_record(text_summary=clean_summary, media_phash=None)
                await log_daily_stat("published")
                logger.info("پست متنی جدید با موفقیت در کانال اصلی منتشر شد.")
                await _reply_in_staging(
                    staged_msg_id,
                    f"✅ <b>منتشر شد در کانال اصلی</b>\n✍️ وضعیت متن: {html.escape(text_status_note)}",
                )
                return

            # ۶. حالت ب: پست دارای رسانه (تکی یا آلبوم/اسلایدی)
            ready_entries: list[tuple[Path, Path | None]] = []
            recorded_phashes: list[str] = []
            media_notes: list[str] = []
            media_index = 0

            for m in ordered_messages:
                if _is_photo_message(m):
                    media_index += 1
                    ok, f_path, phash, wm_note, reject_reason, temps = await _process_single_photo(
                        m,
                        check_limit=check_limit,
                    )
                    all_temp_files.extend(temps)
                    if not ok or not f_path:
                        prefix = f"اسلاید {media_index}: " if len(ordered_messages) > 1 else ""
                        await _reply_in_staging(
                            staged_msg_id,
                            f"🚫 <b>مسدود شد:</b> {html.escape(prefix + reject_reason)}",
                        )
                        return
                    ready_entries.append((f_path, None))
                    if phash:
                        recorded_phashes.append(phash)
                    if wm_note:
                        media_notes.append(wm_note)

                elif _is_video_message(m):
                    media_index += 1
                    ok, f_path, thumb_path, phash, wm_note, reject_reason, temps = await _process_single_video(
                        m,
                        check_limit=check_limit,
                        skip_phash_duplicate=ai_verified_new_text,
                    )
                    all_temp_files.extend(temps)
                    if not ok or not f_path:
                        prefix = f"اسلاید {media_index}: " if len(ordered_messages) > 1 else ""
                        await _reply_in_staging(
                            staged_msg_id,
                            f"🚫 <b>مسدود شد:</b> {html.escape(prefix + reject_reason)}",
                        )
                        return
                    ready_entries.append((f_path, thumb_path))
                    if phash:
                        recorded_phashes.append(phash)
                    if wm_note:
                        media_notes.append(wm_note)

            if not ready_entries:
                logger.info("هیچ رسانه قابل انتشاری در پست یافت نشد.")
                return

            # انتشار نهایی: اگر ۱ فایل باشد معمولی و اگر چند فایل باشد به صورت آلبوم/اسلایدی منتشر می‌شود
            if len(ready_entries) == 1:
                single_file, single_thumb = ready_entries[0]
                is_single_vid = single_file.suffix.lower() in {".mp4", ".mov", ".mkv", ".avi"}
                send_kwargs: dict = {
                    "entity": norm_target,
                    "file": single_file,
                    "caption": final_caption,
                    "supports_streaming": True,
                    "allow_cache": False,
                }
                if is_single_vid:
                    duration, width, height = await _get_video_info(single_file)
                    if width > 0 and height > 0:
                        send_kwargs["attributes"] = [
                            DocumentAttributeVideo(
                                duration=max(1, int(duration)),
                                w=width,
                                h=height,
                                supports_streaming=True,
                            )
                        ]
                    if single_thumb and single_thumb.exists():
                        send_kwargs["thumb"] = single_thumb
                await telethon_client.send_file(**send_kwargs)
            else:
                await _send_slidable_album(
                    target_entity=norm_target,
                    media_entries=ready_entries,
                    caption=final_caption,
                )

            if recorded_phashes:
                for idx, ph in enumerate(recorded_phashes):
                    await add_published_record(
                        text_summary=clean_summary if idx == 0 else None,
                        media_phash=ph,
                    )
            else:
                await add_published_record(text_summary=clean_summary, media_phash=None)

            await log_daily_stat("published")
            logger.info(f"پست رسانه‌ای ({len(ready_entries)} اسلاید/فایل) با موفقیت در کانال اصلی منتشر شد.")

            unique_media_notes = " | ".join(dict.fromkeys(media_notes)) if media_notes else "رسانه تمیز"
            await _reply_in_staging(
                staged_msg_id,
                f"✅ <b>منتشر شد در کانال اصلی</b> ({len(ready_entries)} رسانه)\n"
                f"✍️ وضعیت متن: {html.escape(text_status_note)}\n"
                f"🖼 وضعیت رسانه: {html.escape(unique_media_notes)}",
            )

        except Exception as e:
            logger.error(f"خطای غیرمنتظره در پردازش خط لوله پست: {e}", exc_info=True)
            await _reply_in_staging(
                staged_msg_id,
                f"❌ <b>خطای سیستمی در پردازش پست:</b> <code>{html.escape(type(e).__name__)}</code>",
            )
        finally:
            cleanup_temp_files(*all_temp_files)


def register_telethon_handlers() -> None:
    """ثبت هندلرهای زنده Telethon برای مانیتورینگ کانال‌های مبدا."""

    @telethon_client.on(events.Album())
    async def on_album_post(event: events.Album.Event) -> None:
        if not event.chat_id:
            return
        norm_chat = normalize_channel_id(event.chat_id)
        source_ids = await get_source_channel_ids()
        if norm_chat not in source_ids:
            return

        if not await is_bot_active():
            logger.debug("ربات خاموش است؛ پست آلبومی/اسلایدی نادیده گرفته شد.")
            return

        msgs = list(event.messages)
        if _mark_and_check_already_seen(norm_chat, msgs):
            logger.debug(f"رویداد آلبوم تکراری از کانال {norm_chat} در حافظه نادیده گرفته شد.")
            return

        logger.info(f"پست آلبومی/اسلایدی جدید ({len(msgs)} اسلاید) از کانال {norm_chat} دریافت شد.")
        await _handle_post_pipeline(msgs)

    @telethon_client.on(events.NewMessage())
    async def on_single_post(event: events.NewMessage.Event) -> None:
        # نادیده گرفتن پیام‌های سرویسی تلگرام (مثل تغییر عکس پروفایل کانال مبدا یا پین کردن پیام)
        if event.message.action is not None:
            return
        # پیام‌های عضو آلبوم یا پست اسلایدی دارای grouped_id هستند و در هندلر Album بالا پردازش می‌شوند
        if event.message.grouped_id is not None:
            return
        if not event.chat_id:
            return

        norm_chat = normalize_channel_id(event.chat_id)
        source_ids = await get_source_channel_ids()
        if norm_chat not in source_ids:
            return

        if not await is_bot_active():
            logger.debug("ربات خاموش است؛ پست دریافتی نادیده گرفته شد.")
            return

        if _mark_and_check_already_seen(norm_chat, [event.message]):
            logger.debug(f"پیام تکراری (ID: {event.message.id}) از کانال {norm_chat} در حافظه نادیده گرفته شد.")
            return

        logger.info(f"پست جدید (ID: {event.message.id}) از کانال {norm_chat} دریافت شد.")
        await _handle_post_pipeline([event.message])

    logger.info("هندلرهای مانیتورینگ زنده Telethon (شامل تامنیل ویدیو، ضدتکرار پویا و نشست خبری) با موفقیت ثبت شدند.")

    