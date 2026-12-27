
import os
import asyncio
import logging
import tempfile
import json
import shutil
import time
import math
from pathlib import Path
from urllib.parse import urlparse, unquote

from PIL import Image, ImageDraw, ImageFont
from telegram import Update
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    ContextTypes,
    filters,
)

# ---------------- CONFIG ----------------

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s"
)

logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

TOKEN = os.environ["BOT_TOKEN"]

LOCAL_API = "http://127.0.0.1:8081"

pending = {}
busy = set()
sem = asyncio.Semaphore(1)


# ---------------- COMMAND RUNNER ----------------

async def run_cmd(*args):
    proc = await asyncio.create_subprocess_exec(
        *map(str, args),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE
    )

    try:
        stdout, stderr = await asyncio.wait_for(
            proc.communicate(),
            timeout=7200
        )
    except (asyncio.TimeoutError, asyncio.CancelledError):
        proc.kill()
        await proc.wait()
        raise

    if proc.returncode != 0:
        raise RuntimeError(
            stderr.decode(errors="replace")[-4000:]
        )

    return stdout.decode(errors="replace")


# ---------------- VIDEO INFO ----------------

async def probe_video(path):
    result = await run_cmd(
        "ffprobe",
        "-v", "error",
        "-show_streams",
        "-show_format",
        "-of", "json",
        path
    )

    info = json.loads(result)

    video = next(
        s for s in info["streams"]
        if s["codec_type"] == "video"
    )

    duration = float(
        info["format"].get("duration")
        or video.get("duration")
        or 0
    )

    if duration <= 0:
        raise ValueError("Video duration not found")

    has_audio = any(
        s["codec_type"] == "audio"
        for s in info["streams"]
    )

    return int(video["width"]), duration, has_audio


# ---------------- ROYAL GOLD WATERMARK ----------------

def make_watermark(name, video_width, output):
    name = name.strip()[:50]

    font_paths = [
        "/usr/share/fonts/truetype/dejavu/DejaVuSerif-BoldItalic.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSerif-Bold.ttf",
        "/usr/share/fonts/truetype/liberation2/LiberationSerif-BoldItalic.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSerif-Bold.ttf"
    ]

    font_path = next(
        (p for p in font_paths if os.path.exists(p)),
        None
    )

    if not font_path:
        raise RuntimeError(
            "Font missing. Install fonts-dejavu-core in Docker."
        )

    scale = 2
    font_size = max(24, int(video_width * 0.052))

    max_width = int(video_width * 0.68)

    while font_size > 12:
        font = ImageFont.truetype(
            font_path,
            font_size * scale
        )

        bbox = font.getbbox(name, stroke_width=2 * scale)
        text_width = bbox[2] - bbox[0]

        if text_width <= max_width * scale:
            break

        font_size -= 2

    pad = max(8, int(font_size * 0.22))
    pad *= scale

    text_height = bbox[3] - bbox[1]

    canvas_width = text_width + pad * 2
    canvas_height = text_height + pad * 2 + font_size * scale // 3

    img = Image.new(
        "RGBA",
        (canvas_width, canvas_height),
        (0, 0, 0, 0)
    )

    draw = ImageDraw.Draw(img)

    x = pad - bbox[0]
    y = pad - bbox[1]

    # Deep 3D shadow
    draw.text(
        (x + 5 * scale, y + 6 * scale),
        name,
        font=font,
        fill=(35, 20, 0, 220),
        stroke_width=4 * scale,
        stroke_fill=(35, 20, 0, 230)
    )

    # Text mask
    mask = Image.new("L", img.size, 0)
    mask_draw = ImageDraw.Draw(mask)

    mask_draw.text(
        (x, y),
        name,
        font=font,
        fill=255,
        stroke_width=2 * scale,
        stroke_fill=255
    )

    # Metallic gold gradient
    gradient = Image.new("RGBA", img.size, (0, 0, 0, 0))
    gd = ImageDraw.Draw(gradient)

    gold_colors = [
        (255, 245, 160),
        (255, 205, 45),
        (190, 125, 5),
        (255, 225, 95),
        (255, 250, 190)
    ]

    for py in range(img.height):
        ratio = py / max(1, img.height - 1)
        index = min(
            len(gold_colors) - 2,
            int(ratio * (len(gold_colors) - 1))
        )

        local = ratio * (len(gold_colors) - 1) - index

        c1 = gold_colors[index]
        c2 = gold_colors[index + 1]

        color = tuple(
            int(c1[i] * (1 - local) + c2[i] * local)
            for i in range(3)
        )

        gd.line(
            (0, py, img.width, py),
            fill=(*color, 255)
        )

    img.alpha_composite(
        Image.composite(
            gradient,
            Image.new("RGBA", img.size, (0, 0, 0, 0)),
            mask
        )
    )

    # Curved royal underline
    draw = ImageDraw.Draw(img)

    line_y = pad + text_height + 4 * scale

    points = []
    for i in range(61):
        t = i / 60
        px = pad + (canvas_width - pad * 2) * t
        py = (
            line_y
            + math.sin(t * math.pi) * font_size * scale * 0.12
        )
        points.append((int(px), int(py)))

    draw.line(
        points,
        fill=(255, 205, 55, 255),
        width=max(3, font_size // 5),
        joint="curve"
    )

    # Small gold highlight
    draw.line(
        [
            (points[0][0], points[0][1] - 2 * scale),
            (points[len(points) // 2][0],
             points[len(points) // 2][1] - 2 * scale)
        ],
        fill=(255, 245, 170, 220),
        width=max(1, scale)
    )

    # Resize for smooth anti-aliasing
    final_size = (
        max(2, img.width // scale),
        max(2, img.height // scale)
    )

    img = img.resize(
        final_size,
        Image.Resampling.LANCZOS
    )

    # Even dimensions for video encoding
    if img.width % 2:
        img = img.crop((0, 0, img.width - 1, img.height))

    if img.height % 2:
        img = img.crop((0, 0, img.width, img.height - 1))

    img.save(output)


# ---------------- START ----------------

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "✨ Watermark Bot Ready!\n\n"
        "📥 Video bhejo.\n"
        "✍️ Phir watermark ka naam bhejo."
    )


# ---------------- VIDEO RECEIVER ----------------

async def video_handler(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE
):
    msg = update.message
    key = (msg.chat_id, update.effective_user.id)

    if key in busy:
        await msg.reply_text(
            "⏳ Aapki previous video abhi process ho rahi hai."
        )
        return

    media = msg.video or msg.document

    if not media:
        return

    if msg.document:
        valid = (
            (media.mime_type or "").startswith("video/")
            or (media.file_name or "").lower().endswith(
                (".mp4", ".mkv", ".mov", ".webm", ".avi")
            )
        )

        if not valid:
            await msg.reply_text("❌ Please video file bhejo.")
            return

    pending[key] = media.file_id

    await msg.reply_text(
        "✅ Video received!\n\n"
        "✍️ Ab watermark ka naam bhejo."
    )


# ---------------- NAME RECEIVER ----------------

async def name_handler(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE
):
    msg = update.message
    key = (msg.chat_id, update.effective_user.id)

    if key not in pending or key in busy:
        return

    name = (msg.text or "").strip()

    if not name:
        return

    name = name[:50]
    file_id = pending.pop(key)

    busy.add(key)

    context.application.create_task(
        process_video(
            context.bot,
            msg.chat_id,
            key,
            file_id,
            name
        )
    )


# ---------------- PROCESS VIDEO ----------------

async def process_video(bot, chat_id, key, file_id, name):
    status = None
    temp_dir = None

    try:
        status = await bot.send_message(
            chat_id,
            "⏳ Processing queue mein hai..."
        )

        async with sem:

            temp_dir = tempfile.mkdtemp(
                prefix="watermark_"
            )

            input_path = os.path.join(
                temp_dir, "input.mp4"
            )

            output_path = os.path.join(
                temp_dir, "output.mp4"
            )

            watermark_path = os.path.join(
                temp_dir, "watermark.png"
            )

            await status.edit_text(
                "📥 Video load ho rahi hai..."
            )

            logging.info(
                "GET FILE user=%s",
                key[1]
            )

            tg_file = await bot.get_file(file_id)

            file_path = tg_file.file_path

            if file_path and file_path.startswith("file://"):
                file_path = unquote(
                    urlparse(file_path).path
                )

            if file_path and os.path.isfile(file_path):
                input_path = file_path
                logging.info("Using local video file")

            else:
                await tg_file.download_to_drive(
                    custom_path=input_path
                )

            original_size = os.path.getsize(
                input_path
            )

            logging.info(
                "DOWNLOAD COMPLETE size=%.1f MB",
                original_size / 1024**2
            )

            width, duration, has_audio = await probe_video(
                input_path
            )

            # Approximately original file size
            target_bytes = int(
                original_size * 0.98
            )

            # Reserve space for audio and MP4 overhead
            audio_bitrate = 96000 if has_audio else 0

            total_bitrate = int(
                target_bytes * 8 / duration
            )

            video_bitrate = max(
                10000,
                int(total_bitrate * 0.985) - audio_bitrate
            )

            logging.info(
                "TARGET SIZE=%.1f MB VIDEO BITRATE=%d",
                target_bytes / 1024**2,
                video_bitrate
            )

            # Generate watermark
            await asyncio.to_thread(
                make_watermark,
                name,
                width,
                watermark_path
            )

            with Image.open(watermark_path) as wm:
                wm_width, wm_height = wm.size

            margin = max(
                8,
                int(width * 0.015)
            )

            # Separate black strip height
            bar_height = (
                (wm_height + margin * 2 + 1) // 2
            ) * 2

            # Original video remains below the strip.
            # Watermark never covers the original lecture.
            filter_complex = (
                f"[0:v]"
                f"pad=ceil(iw/2)*2:"
                f"ceil(ih/2)*2+{bar_height}:"
                f"0:{bar_height}:black[base];"
                f"[base][1:v]"
                f"overlay={margin}:{margin}"
                f"[v]"
            )

            cmd = [
                "ffmpeg",
                "-hide_banner",
                "-loglevel", "error",
                "-y",

                "-i", input_path,
                "-i", watermark_path,

                "-filter_complex_threads", "2",
                "-filter_complex", filter_complex,

                "-map", "[v]",
                "-map", "0:a:0?",

                "-c:v", "libx264",
                "-preset", "ultrafast",
                "-threads", "2",
                "-pix_fmt", "yuv420p",

                "-b:v", str(video_bitrate),
                "-maxrate", str(int(video_bitrate * 1.15)),
                "-bufsize", str(video_bitrate * 2),
            ]

            if has_audio:
                cmd += [
                    "-c:a", "aac",
                    "-b:a", str(audio_bitrate)
                ]
            else:
                cmd += ["-an"]

            cmd += [
                "-movflags", "+faststart",
                output_path
            ]

            await status.edit_text(
                "⚡ Fast processing started...\n\n"
                "👑 Royal Gold Watermark\n"
                "🎬 Original lecture content protected."
            )

            logging.info(
                "FFMPEG START user=%s",
                key[1]
            )

            start_time = time.monotonic()

            await run_cmd(*cmd)

            output_size = os.path.getsize(
                output_path
            )

            logging.info(
                "FFMPEG COMPLETE size=%.1f MB time=%.1fs",
                output_size / 1024**2,
                time.monotonic() - start_time
            )

            await status.edit_text(
                "📤 Video ready!\n"
                "Telegram par upload ho rahi hai..."
            )

            logging.info(
                "UPLOAD START user=%s",
                key[1]
            )

            await bot.send_video(
                chat_id=chat_id,
                video=Path(output_path).as_uri(),
                supports_streaming=True,
                read_timeout=1800,
                write_timeout=1800,
                connect_timeout=60,
                pool_timeout=60
            )

            logging.info(
                "UPLOAD COMPLETE user=%s",
                key[1]
            )

            await status.edit_text(
                "✅ Watermark successfully added!\n\n"
                f"📥 Original: {original_size / 1024**2:.1f} MB\n"
                f"📤 Output: {output_size / 1024**2:.1f} MB"
            )

    except Exception:
        logging.exception("VIDEO FAILED")

        try:
            if status:
                await status.edit_text(
                    "❌ Video processing failed.\n"
                    "Please try again."
                )
            else:
                await bot.send_message(
                    chat_id,
                    "❌ Video processing failed."
                )
        except Exception:
            pass

    finally:
        busy.discard(key)

        if temp_dir:
            shutil.rmtree(
                temp_dir,
                ignore_errors=True
            )


# ---------------- BOT START ----------------

def main():
    app = (
        Application.builder()
        .token(TOKEN)
        .base_url(f"{LOCAL_API}/bot")
        .base_file_url(f"{LOCAL_API}/file/bot")
        .local_mode(True)
        .read_timeout(1800)
        .write_timeout(1800)
        .build()
    )

    app.add_handler(
        CommandHandler("start", start)
    )

    app.add_handler(
        MessageHandler(
            filters.VIDEO | filters.Document.ALL,
            video_handler
        )
    )

    app.add_handler(
        MessageHandler(
            filters.TEXT & ~filters.COMMAND,
            name_handler
        )
    )

    logging.info("BOT STARTED")

    app.run_polling(
        drop_pending_updates=True
    )


if __name__ == "__main__":
    main()
