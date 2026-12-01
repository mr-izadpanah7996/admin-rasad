import logging
import re
from telethon import TelegramClient
from telethon.errors import (
    ChannelInvalidError,
    ChannelPrivateError,
    FloodWaitError,
    InviteHashExpiredError,
    InviteHashInvalidError,
    UserAlreadyParticipantError,
    UsernameInvalidError,
    UsernameNotOccupiedError,
)
from telethon.sessions import StringSession
from telethon.tl.functions.channels import JoinChannelRequest, LeaveChannelRequest
from telethon.tl.functions.messages import CheckChatInviteRequest, ImportChatInviteRequest
from telethon.tl.types import Channel, ChatInviteAlready
from config.settings import (
    API_ID,
    API_HASH,
    SESSION_STRING,
    STAGING_GROUP_ID,
    TARGET_CHANNEL_ID,
)
from database.db import normalize_channel_id

logger = logging.getLogger(__name__)

# الگوی تشخیص لینک دعوت خصوصی تلگرام (t.me/+... یا t.me/joinchat/...)
_INVITE_LINK_PATTERN = re.compile(
    r"(?:https?://)?(?:www\.)?(?:t\.me|telegram\.me)/(?:\+|joinchat/)([A-Za-z0-9_-]+)",
    re.IGNORECASE,
)

# الگوی تشخیص لینک عمومی کانال (حتی اگر لینک یک پست خاص مثل t.me/channel/123 باشد)
_PUBLIC_LINK_PATTERN = re.compile(
    r"(?:https?://)?(?:www\.)?(?:t\.me|telegram\.me)/([A-Za-z][A-Za-z0-9_]{3,31})(?:/\d+)?/?$",
    re.IGNORECASE,
)

# ساخت نمونه سراسری کلاینت Telethon با تلاش مجدد نامحدود هنگام قطعی شبکه
telethon_client = TelegramClient(
    StringSession(SESSION_STRING),
    API_ID,
    API_HASH,
    connection_retries=None,
    retry_delay=3,
    auto_reconnect=True,
    flood_sleep_threshold=60,
)


async def start_telethon() -> None:
    """اتصال و راه‌اندازی کلاینت Telethon و اطمینان از معتبر بودن نشست."""
    logger.info("در حال اتصال کلاینت Telethon به سرورهای تلگرام...")
    await telethon_client.connect()

    if not await telethon_client.is_user_authorized():
        raise RuntimeError(
            "❌ نشست (SESSION_STRING) در فایل .env نامعتبر یا منقضی شده است! لطفاً یک نشست جدید بسازید."
        )

    me = await telethon_client.get_me()
    full_name = f"{me.first_name or ''} {me.last_name or ''}".strip()
    username_str = f"@{me.username}" if me.username else "بدون یوزرنیم"
    logger.info(f"کلاینت Telethon با موفقیت متصل شد | اکانت: {full_name} ({username_str})")


async def stop_telethon() -> None:
    """قطع اتصال ایمن کلاینت Telethon هنگام خاموش شدن برنامه."""
    if telethon_client.is_connected():
        await telethon_client.disconnect()
        logger.info("اتصال کلاینت Telethon به‌صورت ایمن بسته شد.")


async def join_and_resolve_channel(raw_input: str) -> tuple[bool, str, dict | None]:
    """
    شناسایی کانال مبدا (از روی @username، لینک عمومی، لینک پست، لینک خصوصی یا آیدی عددی)
    و عضویت خودکار اکانت Telethon در آن کانال.

    :return: تاپل (موفقیت: bool, پیام_نتیجه: str, اطلاعات_کانال: dict | None)
    """
    target = raw_input.strip()
    if not target:
        return False, "لطفاً یوزرنیم، لینک یا آیدی عددی کانال را وارد کنید.", None

    try:
        entity = None

        # حالت ۱: لینک دعوت خصوصی (+hash یا joinchat/hash)
        invite_match = _INVITE_LINK_PATTERN.match(target)
        if invite_match:
            invite_hash = invite_match.group(1)
            try:
                invite_info = await telethon_client(CheckChatInviteRequest(invite_hash))
                if isinstance(invite_info, ChatInviteAlready):
                    entity = invite_info.chat
                else:
                    updates = await telethon_client(ImportChatInviteRequest(invite_hash))
                    if hasattr(updates, "chats") and updates.chats:
                        entity = updates.chats[0]
            except UserAlreadyParticipantError:
                await telethon_client.get_dialogs(limit=50)
                invite_info = await telethon_client(CheckChatInviteRequest(invite_hash))
                if isinstance(invite_info, ChatInviteAlready):
                    entity = invite_info.chat
            except (InviteHashExpiredError, InviteHashInvalidError):
                return False, "لینک دعوت خصوصی نامعتبر یا منقضی شده است.", None

        # حالت ۲: لینک عمومی، لینک پست، یوزرنیم یا آیدی عددی
        if entity is None:
            public_match = _PUBLIC_LINK_PATTERN.match(target)
            if public_match:
                lookup_key: str | int = public_match.group(1)
            elif target.lstrip("-").isdigit():
                lookup_key = normalize_channel_id(int(target))
            else:
                lookup_key = target.lstrip("@")

            try:
                entity = await telethon_client.get_entity(lookup_key)
            except ValueError:
                # در صورت تازه بودن کانال و نبودن در کش محلی، یک بار دیالوگ‌ها را به‌روزرسانی می‌کنیم
                await telethon_client.get_dialogs(limit=50)
                entity = await telethon_client.get_entity(lookup_key)

            # اگر عضو کانال نیستیم، عضو شویم
            if isinstance(entity, Channel) and getattr(entity, "left", False):
                await telethon_client(JoinChannelRequest(entity))

        if not isinstance(entity, Channel) or not getattr(entity, "broadcast", False):
            return False, "مقصد واردشده یک کانال تلگرامی معتبر نیست (گروه یا کاربر عادی مجاز نیست).", None

        channel_id = normalize_channel_id(entity.id)
        username = entity.username if getattr(entity, "username", None) else None
        title = getattr(entity, "title", "بدون عنوان")

        channel_info = {
            "channel_id": channel_id,
            "username": username,
            "title": title,
        }
        return True, f"کانال «{title}» با موفقیت شناسایی و متصل شد.", channel_info

    except FloodWaitError as e:
        logger.warning(f"محدودیت FloodWait تلگرام هنگام عضویت در کانال ({e.seconds} ثانیه): {e}")
        return False, f"تلگرام موقتاً عضویت را محدود کرده است. لطفاً {e.seconds} ثانیه دیگر تلاش کنید.", None
    except (UsernameInvalidError, UsernameNotOccupiedError, ValueError):
        return False, "کانالی با این یوزرنیم یا شناسه در تلگرام پیدا نشد.", None
    except (ChannelPrivateError, ChannelInvalidError):
        return False, "این کانال خصوصی است و اکانت مانیتورینگ به آن دسترسی ندارد.", None
    except Exception as e:
        logger.error(f"خطای پیش‌بینی‌نشده هنگام افزودن کانال '{raw_input}': {e}", exc_info=True)
        return False, f"خطا در بررسی کانال: {e}", None


async def leave_channel_safely(channel_id: int) -> None:
    """خروج ایمن اکانت Telethon از کانال مبدا پس از حذف شدن توسط ادمین."""
    try:
        norm_id = normalize_channel_id(channel_id)
        # قفل امنیتی: هرگز از کانال مقصد یا گروه واسط خارج نشود
        if norm_id in {normalize_channel_id(TARGET_CHANNEL_ID), normalize_channel_id(STAGING_GROUP_ID)}:
            logger.warning(f"تلاش برای خروج از کانال/گروه سیستمی ({norm_id}) مسدود شد.")
            return

        entity = await telethon_client.get_entity(norm_id)
        if isinstance(entity, Channel) and not getattr(entity, "left", True):
            await telethon_client(LeaveChannelRequest(entity))
            logger.info(f"اکانت Telethon از کانال مبدا ({norm_id}) خارج شد.")
    except Exception as e:
        logger.warning(f"خطا در خروج از کانال {channel_id} (ممکن است از قبل خارج شده باشد): {e}")

        