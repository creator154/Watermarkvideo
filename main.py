import os
import asyncio
import logging
import tempfile
import json
import shutil
import time
import ipaddress
import socket
from pathlib import Path
from urllib.parse import urlparse, unquote
from urllib.request import Request, urlopen

from PIL import Image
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

MAX_WATERMARK_BYTES = 10 * 1024 * 1024
MAX_WATERMARK_WIDTH_RATIO = 0.66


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
        raise RuntimeError(stderr.decode(errors="replace")[-4000:])

    return stdout.decode(errors="replace")


# ---------------- VIDEO INFO ----------------

async def probe_video(path):
    result = await run_cmd(
        "ffprobe", "-v", "error",
        "-show_streams", "-show_format",
        "-of", "json", path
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


# ---------------- WATERMARK IMAGE DOWNLOAD ----------------

def validate_public_url(url):
    parsed = urlparse(url)

    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("Valid http/https image URL bhejo.")

    # Avoid localhost/private-network URLs.
    try:
        addresses = socket.getaddrinfo(parsed.hostname, None)
        for item in addresses:
            ip = ipaddress.ip_address(item[4][0])
            if not ip.is_global:
                raise ValueError("Private/local URL allowed nahi hai.")
    except socket.gaierror:
        raise ValueError("Image URL ka domain resolve nahi hua.")


def download_watermark_image(url, output_path, video_width):
    validate_public_url(url)

    request = Request(
        url,
        headers={"User-Agent": "Mozilla/5.0 WatermarkBot/1.0"}
    )

    with urlopen(request, timeout=30) as response:
        content_type = (response.headers.get("Content-Type") or "").lower()
        if not content_type.startswith("image/"):
            raise ValueError("URL se image nahi mili. Direct image URL bhejo.")

        data = response.read(MAX_WATERMARK_BYTES + 1)

    if not data:
        raise ValueError("Image empty hai.")
    if len(data) > MAX_WATERMARK_BYTES:
        raise ValueError("Watermark image 10 MB se chhoti honi chahiye.")

    with open(output_path, "wb") as f:
        f.write(data)

    try:
        with Image.open(output_path) as source:
            source.load()
            image = source.convert("RGBA")
    except Exception as exc:
        raise ValueError("Image format supported nahi hai. PNG/JPG/WebP bhejo.") from exc

    if image.width < 2 or image.height < 2:
        raise ValueError("Watermark image ka size valid nahi hai.")

    # Keep logo reasonably small while preserving its aspect ratio.
    max_width = max(2, int(video_width * MAX_WATERMARK_WIDTH_RATIO))
    if image.width > max_width:
        new_height = max(2, int(image.height * max_width / image.width))
        image = image.resize(
            (max_width, new_height),
            Image.Resampling.LANCZOS
        )

    # Even dimensions are safest for FFmpeg pixel formats.
    new_w = image.width - (image.width % 2)
    new_h = image.height - (image.height % 2)
    image = image.resize(
        (max(2, new_w), max(2, new_h)),
        Image.Resampling.LANCZOS
    )
    image.save(output_path, "PNG", optimize=True)

    return image.width, image.height


# ---------------- START ----------------

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "✨ Image Watermark Bot Ready!\n\n"
        "📥 Pehle video bhejo.\n"
        "🖼️ Phir watermark image ka direct URL bhejo.\n\n"
        "PNG transparent logo best rahega."
    )


# ---------------- VIDEO RECEIVER ----------------

async def video_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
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
        "🖼️ Ab watermark image ka direct URL bhejo.\n"
        "Example: https://example.com/logo.png"
    )


# ---------------- IMAGE URL RECEIVER ----------------

async def image_url_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    key = (msg.chat_id, update.effective_user.id)

    if key not in pending or key in busy:
        return

    url = (msg.text or "").strip()
    if not url.lower().startswith(("http://", "https://")):
        await msg.reply_text(
            "❌ Direct image URL bhejo (http:// ya https:// se start hona chahiye)."
        )
        return

    file_id = pending.pop(key)
    busy.add(key)

    context.application.create_task(
        process_video(
            context.bot,
            msg.chat_id,
            key,
            file_id,
            url
        )
    )


# ---------------- PROCESS VIDEO ----------------

async def process_video(bot, chat_id, key, file_id, image_url):
    status = None
    temp_dir = None

    try:
        status = await bot.send_message(
            chat_id,
            "⏳ Processing queue mein hai..."
        )

        async with sem:
            temp_dir = tempfile.mkdtemp(prefix="watermark_")

            input_path = os.path.join(temp_dir, "input.mp4")
            output_path = os.path.join(temp_dir, "output.mp4")
            watermark_path = os.path.join(temp_dir, "watermark.png")
            raw_watermark_path = os.path.join(temp_dir, "watermark_download")

            await status.edit_text("📥 Video download ho rahi hai...")

            logging.info("GET FILE user=%s", key[1])
            tg_file = await bot.get_file(file_id)
            file_path = tg_file.file_path

            if file_path and file_path.startswith("file://"):
                file_path = unquote(urlparse(file_path).path)

            if file_path and os.path.isfile(file_path):
                input_path = file_path
                logging.info("Using local video file")
            else:
                await tg_file.download_to_drive(custom_path=input_path)

            original_size = os.path.getsize(input_path)
            logging.info(
                "DOWNLOAD COMPLETE size=%.1f MB",
                original_size / 1024**2
            )

            width, duration, has_audio = await probe_video(input_path)

            await status.edit_text("🖼️ Watermark image download ho rahi hai...")
            wm_width, wm_height = await asyncio.to_thread(
                download_watermark_image,
                image_url,
                watermark_path,
                width
            )

            margin = max(8, int(width * 0.015))
            bar_height = ((wm_height + margin * 2 + 1) // 2) * 2

            # Original video frame is kept at its original resolution.
            # A black band is added above it so the logo never covers content.
            filter_complex = (
                f"[0:v]pad=ceil(iw/2)*2:"
                f"ceil(ih/2)*2+{bar_height}:"
                f"0:{bar_height}:black[base];"
                f"[1:v]format=rgba[logo];"
                f"[base][logo]overlay={margin}:{margin}:format=auto[v]"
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
                "-crf", "17",
                "-threads", "0",
                "-pix_fmt", "yuv420p",
                "-fps_mode", "passthrough",
                "-map_metadata", "0",
            ]

            if has_audio:
                cmd += ["-c:a", "aac", "-b:a", "192k"]
            else:
                cmd += ["-an"]

            cmd += ["-movflags", "+faststart", output_path]

            await status.edit_text(
                "⚡ Video processing started...\n\n"
                "🖼️ Image watermark added\n"
                "🎬 Original video resolution retained\n"
                "✨ High-quality encoding"
            )

            logging.info("FFMPEG START user=%s", key[1])
            start_time = time.monotonic()

            await run_cmd(*cmd)

            output_size = os.path.getsize(output_path)
            logging.info(
                "FFMPEG COMPLETE size=%.1f MB time=%.1fs",
                output_size / 1024**2,
                time.monotonic() - start_time
            )

            await status.edit_text(
                "📤 Video ready!\nTelegram par upload ho rahi hai..."
            )

            logging.info("UPLOAD START user=%s", key[1])
            await bot.send_video(
                chat_id=chat_id,
                video=Path(output_path).as_uri(),
                supports_streaming=True,
                read_timeout=1800,
                write_timeout=1800,
                connect_timeout=60,
                pool_timeout=60
            )
            logging.info("UPLOAD COMPLETE user=%s", key[1])

            await status.edit_text(
                "✅ Watermark successfully added!\n\n"
                f"📥 Original: {original_size / 1024**2:.1f} MB\n"
                f"📤 Output: {output_size / 1024**2:.1f} MB"
            )

    except Exception as exc:
        logging.exception("VIDEO FAILED")
        try:
            message = f"❌ Processing failed.\n{str(exc)[:700]}"
            if status:
                await status.edit_text(message)
            else:
                await bot.send_message(chat_id, message)
        except Exception:
            pass

    finally:
        busy.discard(key)
        if temp_dir:
            shutil.rmtree(temp_dir, ignore_errors=True)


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

    app.add_handler(CommandHandler("start", start))
    app.add_handler(
        MessageHandler(filters.VIDEO | filters.Document.ALL, video_handler)
    )
    app.add_handler(
        MessageHandler(filters.TEXT & ~filters.COMMAND, image_url_handler)
    )

    logging.info("BOT STARTED")
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
