import os
import asyncio
import logging
import tempfile
import json
import shutil
import time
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


async def run_cmd(*args):
    proc = await asyncio.create_subprocess_exec(
        *map(str, args),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE
    )

    try:
        stdout, stderr = await asyncio.wait_for(
            proc.communicate(), timeout=7200
        )
    except (asyncio.TimeoutError, asyncio.CancelledError):
        proc.kill()
        await proc.wait()
        raise

    if proc.returncode != 0:
        raise RuntimeError(
            stderr.decode(errors="replace")[-3000:]
        )

    return stdout.decode(errors="replace")


async def probe_video(path):
    data = await run_cmd(
        "ffprobe", "-v", "error",
        "-show_streams", "-show_format",
        "-of", "json", path
    )

    info = json.loads(data)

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


def make_watermark(name, video_width, output):
    name = name.strip()[:50]

    font_paths = [
        "/usr/share/fonts/truetype/dejavu/DejaVuSerif-Bold.ttf",
        "/usr/share/fonts/truetype/liberation2/LiberationSerif-Bold.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSerif-Bold.ttf"
    ]

    font_path = next(
        (p for p in font_paths if os.path.exists(p)),
        None
    )

    if not font_path:
        raise RuntimeError("Bold serif font missing")

    size = max(24, int(video_width * 0.055))
    max_width = int(video_width * 0.75)

    while True:
        font = ImageFont.truetype(font_path, size)
        bbox = font.getbbox(name)

        tw = bbox[2] - bbox[0]
        th = bbox[3] - bbox[1]

        if tw <= max_width or size <= 12:
            break

        size -= 2

    pad = max(8, size // 4)
    underline = max(5, size // 4)

    img = Image.new(
        "RGBA",
        (tw + pad * 2, th + pad * 2 + underline),
        (0, 0, 0, 0)
    )

    draw = ImageDraw.Draw(img)

    x = pad - bbox[0]
    y = pad - bbox[1]

    draw.text(
        (x + 2, y + 2),
        name,
        font=font,
        fill=(50, 30, 5, 220),
        stroke_width=2,
        stroke_fill=(50, 30, 5, 220)
    )

    draw.text(
        (x, y),
        name,
        font=font,
        fill=(255, 210, 75, 255),
        stroke_width=1,
        stroke_fill=(135, 85, 15, 255)
    )

    line_y = pad + th + max(2, size // 10)

    draw.arc(
        (
            pad,
            line_y - underline,
            pad + tw,
            line_y + underline
        ),
        start=0,
        end=180,
        fill=(255, 205, 65, 255),
        width=max(2, size // 15)
    )

    img.save(output)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "✨ Watermark Bot Ready!\n\n"
        "📥 Video bhejo, phir watermark ka naam batao."
    )


async def video_handler(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE
):
    msg = update.message
    key = (msg.chat_id, update.effective_user.id)

    if key in busy:
        await msg.reply_text("⏳ Pehle wali video process ho rahi hai.")
        return

    media = msg.video or msg.document

    if not media:
        return

    if msg.document and not (
        (media.mime_type or "").startswith("video/")
        or (media.file_name or "").lower().endswith(
            (".mp4", ".mkv", ".mov", ".webm", ".avi")
        )
    ):
        await msg.reply_text("Video file bhejo.")
        return

    pending[key] = media.file_id

    await msg.reply_text(
        "✨ Video received!\n\n"
        "✍️ Ab watermark ka naam bhejo."
    )


async def name_handler(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE
):
    msg = update.message
    key = (msg.chat_id, update.effective_user.id)

    if key not in pending or key in busy:
        return

    name = (msg.text or "").strip()[:50]

    if not name:
        return

    file_id = pending.pop(key)
    busy.add(key)

    context.application.create_task(
        process_video(
            context.bot, msg.chat_id, key, file_id, name
        )
    )


async def process_video(bot, chat_id, key, file_id, name):
    status = None
    temp_dir = None

    try:
        status = await bot.send_message(
            chat_id, "⏳ Video processing queue mein hai..."
        )

        async with sem:
            temp_dir = tempfile.mkdtemp(prefix="watermark_")

            input_path = os.path.join(temp_dir, "input.mp4")
            output_path = os.path.join(temp_dir, "output.mp4")
            watermark_path = os.path.join(temp_dir, "watermark.png")

            await status.edit_text("📥 Video load ho rahi hai...")

            logging.info("GET FILE user=%s", key[1])
            tg_file = await bot.get_file(file_id)

            file_path = tg_file.file_path

            if file_path and file_path.startswith("file://"):
                file_path = unquote(urlparse(file_path).path)

            if file_path and os.path.isfile(file_path):
                input_path = file_path
                logging.info("Using local video file")
            else:
                await tg_file.download_to_drive(
                    custom_path=input_path
                )

            original_size = os.path.getsize(input_path)

            logging.info(
                "INPUT SIZE=%.1f MB",
                original_size / 1024**2
            )

            width, duration, has_audio = await probe_video(
                input_path
            )

            # Target: approximately original file size.
            target_bytes = int(original_size * 0.98)

            total_bitrate = int(
                target_bytes * 8 / duration
            )

            audio_bitrate = 96000 if has_audio else 0

            # Reserve 1% for container overhead.
            video_bitrate = max(
                10000,
                int(total_bitrate * 0.99) - audio_bitrate
            )

            logging.info(
                "TARGET=%.1f MB VIDEO BITRATE=%d bps",
                target_bytes / 1024**2,
                video_bitrate
            )

            await asyncio.to_thread(
                make_watermark, name, width, watermark_path
            )

            margin = max(12, int(width * 0.025))

            cmd = [
                "ffmpeg",
                "-hide_banner",
                "-loglevel", "error",
                "-y",
                "-i", input_path,
                "-i", watermark_path,
                "-filter_complex_threads", "2",
                "-filter_complex",
                f"[0:v][1:v]overlay={margin}:{margin}[v]",
                "-map", "[v]",
                "-map", "0:a:0?",
                "-c:v", "libx264",
                "-preset", "ultrafast",
                "-threads", "2",
                "-pix_fmt", "yuv420p",
                "-b:v", str(video_bitrate),
                "-maxrate", str(video_bitrate),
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
                "⚡ Fast watermark processing...\n"
                "🎬 Original size ke aas-paas output ban raha hai."
            )

            logging.info("FFMPEG START")
            start_time = time.monotonic()

            await run_cmd(*cmd)

            output_size = os.path.getsize(output_path)

            logging.info(
                "FFMPEG COMPLETE size=%.1f MB time=%.1fs",
                output_size / 1024**2,
                time.monotonic() - start_time
            )

            await status.edit_text(
                "📤 Video ready! Upload ho rahi hai..."
            )

            logging.info("UPLOAD START")

            await bot.send_video(
                chat_id=chat_id,
                video=Path(output_path).as_uri(),
                supports_streaming=True,
                read_timeout=1800,
                write_timeout=1800,
                connect_timeout=60,
                pool_timeout=60
            )

            logging.info("UPLOAD COMPLETE")

            await status.edit_text(
                "✅ Watermark successfully added!\n\n"
                f"📥 Input: {original_size / 1024**2:.1f} MB\n"
                f"📤 Output: {output_size / 1024**2:.1f} MB"
            )

    except Exception:
        logging.exception("VIDEO FAILED")

        try:
            await bot.send_message(
                chat_id,
                "❌ Processing failed. Dobara try karo."
            )
        except Exception:
            pass

    finally:
        busy.discard(key)

        if temp_dir:
            shutil.rmtree(temp_dir, ignore_errors=True)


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

    app.add_handler(CommandHandler("start", start))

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

    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
