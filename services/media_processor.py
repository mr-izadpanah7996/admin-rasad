import asyncio
import json
import logging
import uuid
from pathlib import Path
import imagehash
from PIL import Image, ImageDraw, ImageFilter, ImageOps, ImageStat
from config.settings import (
    PHASH_SIMILARITY_THRESHOLD,
    TEMP_DIR,
    WATERMARK_PATH,
)

logger = logging.getLogger(__name__)


# ==========================================
# ۱. محاسبه اثر انگشت تصویری (pHash) و ضدتکرار
# ==========================================

def _calc_phash_sync(image_path: Path) -> str | None:
    try:
        with Image.open(image_path) as raw_img:
            img = ImageOps.exif_transpose(raw_img).convert("RGB")
            return str(imagehash.phash(img))
    except Exception as e:
        logger.error(f"خطا در محاسبه pHash تصویر {image_path.name}: {e}")
        return None


async def compute_image_phash(image_path: Path) -> str | None:
    """محاسبه غیرمسدودکننده اثر انگشت تصویری (pHash) برای تشخیص تصاویر تکراری."""
    if not image_path.exists():
        return None
    return await asyncio.to_thread(_calc_phash_sync, image_path)


def is_duplicate_phash(new_phash: str | None, existing_phashes: list[str]) -> bool:
    """مقایسه فاصله همینگ (Hamming Distance) اثر انگشت جدید با آرشیو ۲۴ ساعت اخیر."""
    if not new_phash or not existing_phashes:
        return False
    try:
        target_hash = imagehash.hex_to_hash(new_phash)
    except Exception:
        return False

    for old_str in existing_phashes:
        try:
            old_hash = imagehash.hex_to_hash(old_str)
            if (target_hash - old_hash) <= PHASH_SIMILARITY_THRESHOLD:
                return True
        except Exception:
            continue
    return False


# ==========================================
# ۲. جایگزینی هوشمند واترمارک روی تصویر (Pillow)
# ==========================================

def _box_to_pixels(box_2d: list[int], width: int, height: int, pad_ratio: float = 0.08) -> tuple[int, int, int, int]:
    """
    تبدیل مختصات نسبی [ymin, xmin, ymax, xmax] (بازه ۰ تا ۱۰۰۰) به مختصات پیکسلی (x1, y1, x2, y2)
    همراه با حاشیه امن (Padding) برای پوشش کامل واترمارک قبلی.
    """
    ymin, xmin, ymax, xmax = box_2d
    x1 = int((xmin / 1000.0) * width)
    y1 = int((ymin / 1000.0) * height)
    x2 = int((xmax / 1000.0) * width)
    y2 = int((ymax / 1000.0) * height)

    box_w = max(10, x2 - x1)
    box_h = max(10, y2 - y1)
    pad_x = int(box_w * pad_ratio)
    pad_y = int(box_h * pad_ratio)

    x1 = max(0, x1 - pad_x)
    y1 = max(0, y1 - pad_y)
    x2 = min(width, x2 + pad_x)
    y2 = min(height, y2 + pad_y)
    return x1, y1, x2, y2


def _get_pixels(crop_img: Image.Image) -> list[tuple[int, int, int]]:
    if hasattr(crop_img, "get_flattened_data"):
        return list(crop_img.get_flattened_data())
    return list(crop_img.getdata())


def _sample_surrounding_color(img: Image.Image, x1: int, y1: int, x2: int, y2: int) -> tuple[int, int, int]:
    """
    نمونه‌برداری دقیق فقط از نوار حاشیه بیرونی اطراف کادر واترمارک (بدون تاثیر گرفتن از رنگ خودِ واترمارک).
    """
    w, h = img.size
    margin = 6
    border_pixels: list[tuple[int, int, int]] = []

    if y1 - margin >= 0:
        top_strip = img.crop((max(0, x1 - margin), max(0, y1 - margin), min(w, x2 + margin), y1))
        border_pixels.extend(_get_pixels(top_strip))
    if y2 + margin <= h:
        bot_strip = img.crop((max(0, x1 - margin), y2, min(w, x2 + margin), min(h, y2 + margin)))
        border_pixels.extend(_get_pixels(bot_strip))
    if x1 - margin >= 0:
        left_strip = img.crop((max(0, x1 - margin), y1, x1, y2))
        border_pixels.extend(_get_pixels(left_strip))
    if x2 + margin <= w:
        right_strip = img.crop((x2, y1, min(w, x2 + margin), y2))
        border_pixels.extend(_get_pixels(right_strip))

    if not border_pixels:
        crop = img.crop((max(0, x1 - margin), max(0, y1 - margin), min(w, x2 + margin), min(h, y2 + margin)))
        stat = ImageStat.Stat(crop)
        return tuple(int(c) for c in stat.median[:3])  # type: ignore

    rs = sorted(p[0] for p in border_pixels)
    gs = sorted(p[1] for p in border_pixels)
    bs = sorted(p[2] for p in border_pixels)
    mid = len(border_pixels) // 2
    return (rs[mid], gs[mid], bs[mid])


def _replace_image_watermark_sync(image_path: Path, box_2d: list[int], output_path: Path) -> Path:
    with Image.open(image_path) as raw_img:
        base_img = ImageOps.exif_transpose(raw_img)
        img = base_img.convert("RGBA")
        w, h = img.size
        x1, y1, x2, y2 = _box_to_pixels(box_2d, w, h)
        box_w = max(20, x2 - x1)
        box_h = max(20, y2 - y1)

        bg_color = _sample_surrounding_color(img.convert("RGB"), x1, y1, x2, y2)
        patch = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        draw = ImageDraw.Draw(patch)
        radius = max(4, min(box_w, box_h) // 6)
        draw.rounded_rectangle([x1, y1, x2, y2], radius=radius, fill=(*bg_color, 248))
        patch = patch.filter(ImageFilter.GaussianBlur(radius=2.2))
        img = Image.alpha_composite(img, patch)

        if WATERMARK_PATH.exists():
            with Image.open(WATERMARK_PATH) as wm_raw:
                wm = wm_raw.convert("RGBA")
                max_logo_w = min(int(w * 0.28), max(box_w + 16, int(w * 0.16)))
                max_logo_h = min(int(h * 0.14), max(box_h + 12, int(h * 0.08)))
                wm.thumbnail((max_logo_w, max_logo_h), Image.Resampling.LANCZOS)

                cx = (x1 + x2) // 2
                cy = (y1 + y2) // 2
                paste_x = max(8, min(w - wm.width - 8, cx - wm.width // 2))
                paste_y = max(8, min(h - wm.height - 8, cy - wm.height // 2))

                img.alpha_composite(wm, dest=(paste_x, paste_y))

        final_rgb = img.convert("RGB")
        final_rgb.save(output_path, format="JPEG", quality=92, optimize=True)

    return output_path


async def replace_image_watermark(image_path: Path, box_2d: list[int]) -> Path:
    """
    جایگزینی واترمارک کانال هواداری روی تصویر با لوگوی کانال مقصد.
    در صورت نبودن مختصات یا بروز خطا، مسیر همان فایل اصلی برگردانده می‌شود.
    """
    if not box_2d or len(box_2d) != 4 or not image_path.exists():
        return image_path

    output_path = TEMP_DIR / f"wm_{uuid.uuid4().hex[:10]}.jpg"
    try:
        return await asyncio.to_thread(_replace_image_watermark_sync, image_path, box_2d, output_path)
    except Exception as e:
        logger.error(f"خطا در جایگزینی واترمارک تصویر {image_path.name}: {e}")
        cleanup_temp_files(output_path)
        return image_path


# ==========================================
# ۳. استخراج فریم، تامنیل و جایگزینی واترمارک ویدیو (FFmpeg)
# ==========================================

async def _run_subprocess(cmd: list[str]) -> tuple[int, str, str]:
    """اجرای غیرمسدودکننده دستورات FFmpeg و FFprobe."""
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await proc.communicate()
    return proc.returncode or 0, stdout.decode("utf-8", errors="ignore"), stderr.decode("utf-8", errors="ignore")


async def _get_video_info(video_path: Path) -> tuple[float, int, int]:
    """استخراج مدت زمان (ثانیه)، عرض و ارتفاع ویدیو با ffprobe."""
    cmd = [
        "ffprobe",
        "-v", "error",
        "-select_streams", "v:0",
        "-show_entries", "stream=width,height:format=duration",
        "-of", "json",
        str(video_path),
    ]
    code, out, err = await _run_subprocess(cmd)
    if code != 0 or not out:
        logger.warning(f"خطا در اجرای ffprobe روی {video_path.name}: {err}")
        return 0.0, 0, 0

    try:
        data = json.loads(out)
        duration = float(data.get("format", {}).get("duration", 0.0))
        streams = data.get("streams", [])
        width = int(streams[0].get("width", 0)) if streams else 0
        height = int(streams[0].get("height", 0)) if streams else 0
        return duration, width, height
    except Exception as e:
        logger.warning(f"خطا در خواندن خروجی ffprobe: {e}")
        return 0.0, 0, 0


async def _extract_single_frame(video_path: Path, timestamp: float, out_path: Path) -> Path | None:
    cmd = [
        "ffmpeg",
        "-y",
        "-ss", f"{timestamp:.2f}",
        "-i", str(video_path),
        "-frames:v", "1",
        "-q:v", "3",
        str(out_path),
    ]
    code, _, _ = await _run_subprocess(cmd)
    if code == 0 and out_path.exists() and out_path.stat().st_size > 0:
        return out_path
    cleanup_temp_files(out_path)
    return None


async def extract_video_frames(video_path: Path) -> list[Path]:
    """
    استخراج هم‌زمان ۳ فریم کلیدی از ابتدا (۱۰٪)، وسط (۵۰٪) و انتها (۸۵٪) ویدیو
    برای ارسال به جمینای جهت بررسی ثابت یا متحرک بودن واترمارک.
    """
    if not video_path.exists():
        return []

    duration, _, _ = await _get_video_info(video_path)
    if duration <= 0:
        timestamps = [0.5]
    elif duration < 2.0:
        timestamps = [0.1, duration * 0.5]
    else:
        timestamps = [
            max(0.2, duration * 0.10),
            duration * 0.50,
            max(0.5, duration * 0.85),
        ]

    prefix = uuid.uuid4().hex[:8]
    tasks = [
        _extract_single_frame(video_path, ts, TEMP_DIR / f"frame_{prefix}_{idx}.jpg")
        for idx, ts in enumerate(timestamps, start=1)
    ]
    results = await asyncio.gather(*tasks)
    return [fp for fp in results if fp is not None]


async def generate_video_thumbnail(video_path: Path) -> Path | None:
    """
    تولید تصویر تامنیل استاندارد تلگرام (JPEG، ابعاد زوج و حداکثر عرض ۳۲۰ پیکسل)
    از ویدیوی پردازش‌شده تا تامنیل ویدیو هنگام انتشار در کانال حفظ شود.
    """
    if not video_path.exists():
        return None

    duration, _, _ = await _get_video_info(video_path)
    ts = 0.5 if duration <= 1.0 else min(2.0, duration * 0.20)
    thumb_path = TEMP_DIR / f"thumb_{uuid.uuid4().hex[:10]}.jpg"

    cmd = [
        "ffmpeg",
        "-y",
        "-ss", f"{ts:.2f}",
        "-i", str(video_path),
        "-frames:v", "1",
        "-vf", "scale='trunc(min(320,iw)/2)*2':-2",
        "-q:v", "4",
        str(thumb_path),
    ]
    code, _, _ = await _run_subprocess(cmd)
    if code == 0 and thumb_path.exists() and thumb_path.stat().st_size > 0:
        return thumb_path

    cleanup_temp_files(thumb_path)
    return None


async def replace_video_watermark(video_path: Path, box_2d: list[int]) -> Path:
    """
    محو کردن واترمارک ثابت کانال هواداری روی ویدیو با فیلتر delogo
    و چسباندن لوگوی کانال مقصد روی همان ناحیه با FFmpeg.
    """
    if not box_2d or len(box_2d) != 4 or not video_path.exists():
        return video_path

    _, width, height = await _get_video_info(video_path)
    if width <= 0 or height <= 0:
        return video_path

    x1, y1, x2, y2 = _box_to_pixels(box_2d, width, height, pad_ratio=0.05)

    x1 = max(2, min(width - 14, x1))
    y1 = max(2, min(height - 14, y1))
    x2 = max(x1 + 10, min(width - 2, x2))
    y2 = max(y1 + 10, min(height - 2, y2))

    box_w = x2 - x1
    box_h = y2 - y1

    output_path = TEMP_DIR / f"wm_vid_{uuid.uuid4().hex[:10]}.mp4"

    if WATERMARK_PATH.exists():
        max_logo_w = min(int(width * 0.26), max(box_w + 16, int(width * 0.15)))
        max_logo_h = min(int(height * 0.12), max(box_h + 12, int(height * 0.08)))
        cx = (x1 + x2) // 2
        cy = (y1 + y2) // 2

        filter_complex = (
            f"[0:v]delogo=x={x1}:y={y1}:w={box_w}:h={box_h}[cleaned];"
            f"[1:v]scale={max_logo_w}:{max_logo_h}:force_original_aspect_ratio=decrease[logo];"
            f"[cleaned][logo]overlay=x=max(10\\,min(W-w-10\\,{cx}-w/2)):y=max(10\\,min(H-h-10\\,{cy}-h/2)),"
            f"scale=trunc(iw/2)*2:trunc(ih/2)*2[outv]"
        )
        cmd = [
            "ffmpeg",
            "-y",
            "-i", str(video_path),
            "-i", str(WATERMARK_PATH),
            "-filter_complex", filter_complex,
            "-map", "[outv]",
            "-map", "0:a?",
            "-c:v", "libx264",
            "-preset", "veryfast",
            "-crf", "23",
            "-pix_fmt", "yuv420p",
            "-c:a", "copy",
            "-movflags", "+faststart",
            str(output_path),
        ]
    else:
        cmd = [
            "ffmpeg",
            "-y",
            "-i", str(video_path),
            "-vf", f"delogo=x={x1}:y={y1}:w={box_w}:h={box_h},scale=trunc(iw/2)*2:trunc(ih/2)*2",
            "-c:v", "libx264",
            "-preset", "veryfast",
            "-crf", "23",
            "-pix_fmt", "yuv420p",
            "-c:a", "copy",
            "-movflags", "+faststart",
            str(output_path),
        ]

    code, _, err = await _run_subprocess(cmd)
    if code == 0 and output_path.exists() and output_path.stat().st_size > 0:
        return output_path

    logger.error(f"خطا در اجرای FFmpeg برای جایگزینی واترمارک ویدیو: {err}")
    cleanup_temp_files(output_path)
    return video_path


def cleanup_temp_files(*paths: Path | None) -> None:
    """حذف فوری فایل‌های موقت پس از اتمام ارسال پست."""
    for p in paths:
        if p and isinstance(p, Path) and p.exists():
            try:
                p.unlink(missing_ok=True)
            except Exception as e:
                logger.warning(f"خطا در حذف فایل موقت {p.name}: {e}")

                