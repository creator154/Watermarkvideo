import os
import asyncio
import logging
import tempfile
import shutil
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont
from telegram import Update
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    ContextTypes,
    filters,
)

TOKEN = os.environ["BOT_TOKEN"]

LOCAL_API = "http://127.0.0.1:8081/bot"
LOCAL_FILE_API = "http://127.0.0.1:8081/file/bot"

WATERMARK = "Sumit Study"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
)

logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

log = logging.getLogger("watermark")

busy = set()
sem = asyncio.Semaphore(1)

FONT_PATHS = [
    "/usr/share/fonts/truetype/dejavu/DejaVuSerif-Bold.ttf",
    "/usr/share/fonts/truetype/liberation2/LiberationSerif-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSerif-Bold.ttf",
]


async def run_cmd(*args, timeout=7200):
    proc = await asyncio.create_subprocess_exec(
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )

    try:
        out, err = await asyncio.wait_for(
            proc.communicate(),
            timeout=timeout,
        )
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        raise RuntimeError("Processing timeout")

    if proc.returncode != 0:
        raise RuntimeError(
            err.decode(errors="replace")[-1500:]
        )

    return out.decode(errors="replace").strip()


def make_watermark(width, output):
    size = max(18, int(width * 0.038))
    font = None

    for path in FONT_PATHS:
        if os.path.exists(path):
            font = ImageFont.truetype(path, size)
            break

    if font is None:
        font = ImageFont.load_default(size=size)

    pad = max(4, size // 5)

    temp = Image.new("RGBA", (1, 1))
    draw = ImageDraw.Draw(temp)

    bbox = draw.textbbox(
        (0, 0), WATERMARK, font=font
    )

    tw = bbox[2] - bbox[0]
    th = bbox[3] - bbox[1]

    img = Image.new(
        "RGBA",
        (tw + pad * 2, th + pad * 3),
        (0, 0, 0, 0),
    )

    draw = ImageDraw.Draw(img)
    x = pad - bbox[0]
    y = pad - bbox[1]

    draw.text(
        (x + 1, y + 2),
        WATERMARK,
        font=font,
        fill=(45, 30, 15, 150),
    )

    draw.text(
        (x, y),
        WATERMARK,
        font=font,
        fill=(255, 220, 155, 225),
    )

    points = []

    for i in range(tw + 1):
        t = i / max(1, tw)
        curve = int(3 * (1 - (2 * t - 1) ** 2))

        points.append(
            (pad + i, pad + th + 3 + curve)
        )

    draw.line(
        points,
        fill=(255, 215, 145, 200),
        width=max(1, size // 22),
    )

    img.save(output)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.effective_message.reply_text(
        "👋 Welcome!\n\n"
        "🎬 Video bhejo, watermark laga kar "
        "wapas bhej dunga."
    )


async def process_video(message, media, context, uid, status):
    workdir = None

    try:
        async with sem:
            workdir = tempfile.mkdtemp(prefix="wm_")

            src = os.path.join(workdir, "input.mp4")
            dst = os.path.join(workdir, "output.mp4")
            png = os.path.join(workdir, "watermark.png")

            log.info(
                "START user=%s size=%.1f MB",
                uid,
                (media.file_size or 0) / 1024**2,
            )

            await status.edit_text(
                "📥 Video download ho rahi hai..."
            )

            log.info("GET FILE user=%s", uid)

            tgfile = await context.bot.get_file(
                media.file_id,
                read_timeout=180,
                connect_timeout=30,
            )

            if tgfile.file_path and os.path.isfile(tgfile.file_path):
                src = tgfile.file_path
                log.info("Using local video file")
            else:
                await tgfile.download_to_drive(
                    custom_path=src,
                    read_timeout=900,
                    write_timeout=900,
                    connect_timeout=30,
                )

            original_size = os.path.getsize(src)

            log.info(
                "DOWNLOAD COMPLETE %.1f MB",
                original_size / 1024**2,
            )

            width_str = await run_cmd(
                "ffprobe", "-v", "error",
                "-select_streams", "v:0",
                "-show_entries", "stream=width",
                "-of", "default=noprint_wrappers=1:nokey=1",
                src,
                timeout=60,
            )

            width = int(width_str.splitlines()[0])

            duration_str = await run_cmd(
                "ffprobe", "-v", "error",
                "-show_entries", "format=duration",
                "-of", "default=noprint_wrappers=1:nokey=1",
                src,
                timeout=60,
            )

            duration = float(duration_str)

            if duration <= 0:
                raise RuntimeError("Invalid video duration")

            # Original size ke aas-paas output target
            total_kbps = int(
                original_size * 8 * 0.98 / duration / 1000
            )

            audio_kbps = 96
            video_kbps = total_kbps - audio_kbps

            if video_kbps < 50:
                raise RuntimeError("Video bitrate too low")

            make_watermark(width, png)

            margin = max(12, int(width * 0.025))

            await status.edit_text(
                "🎨 Watermark lag raha hai...\n"
                "⚡ Fast processing mode active."
            )

            log.info(
                "FFMPEG START user=%s bitrate=%s",
                uid,
                video_kbps,
            )

            await run_cmd(
                "ffmpeg", "-y",
                "-i", src,
                "-i", png,
                "-filter_complex_threads", "1",
                "-filter_complex",
                f"[0:v][1:v]overlay={margin}:{margin}[v]",
                "-map", "[v]",
                "-map", "0:a:0?",
                "-c:v", "libx264",
                "-preset", "ultrafast",
                "-b:v", f"{video_kbps}k",
                "-maxrate", f"{video_kbps}k",
                "-bufsize", f"{video_kbps * 2}k",
                "-threads", "2",
                "-pix_fmt", "yuv420p",
                "-c:a", "aac",
                "-b:a", f"{audio_kbps}k",
                "-movflags", "+faststart",
                dst,
                timeout=7200,
            )

            output_size = os.path.getsize(dst)

            log.info(
                "FFMPEG COMPLETE %.1f MB",
                output_size / 1024**2,
            )

            await status.edit_text(
                "📤 Video upload ho rahi hai..."
            )

            log.info("UPLOAD START user=%s", uid)

            await context.bot.send_video(
                chat_id=message.chat_id,
                video=Path(dst).resolve().as_uri(),
                supports_streaming=True,
                read_timeout=900,
                write_timeout=900,
                connect_timeout=30,
                pool_timeout=60,
            )

            log.info("UPLOAD COMPLETE user=%s", uid)

            try:
                await status.delete()
            except Exception:
                pass

    except Exception:
        log.exception("VIDEO FAILED user=%s", uid)

        try:
            await status.edit_text(
                "❌ Video process nahi ho payi.\n"
                "Thodi der baad dobara try karo."
            )
        except Exception:
            pass

    finally:
        if workdir:
            shutil.rmtree(workdir, ignore_errors=True)

        busy.discard(uid)


async def video_handler(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    message = update.effective_message
    uid = update.effective_user.id

    media = message.video or message.document

    if not media:
        return

    if uid in busy:
        await message.reply_text(
            "⏳ Tumhari video pehle se process ho rahi hai."
        )
        return

    busy.add(uid)

    try:
        status = await message.reply_text(
            "⏳ Video processing start ho rahi hai...\n"
            "Please wait."
        )

        context.application.create_task(
            process_video(
                message, media, context, uid, status
            )
        )

    except Exception:
        busy.discard(uid)
        log.exception("Handler failed")


def main():
    app = (
        Application.builder()
        .token(TOKEN)
        .base_url(LOCAL_API)
        .base_file_url(LOCAL_FILE_API)
        .local_mode(True)
        .concurrent_updates(4)
        .connect_timeout(30)
        .read_timeout(120)
        .write_timeout(900)
        .build()
    )

    app.add_handler(CommandHandler("start", start))

    app.add_handler(
        MessageHandler(
            filters.VIDEO | filters.Document.VIDEO,
            video_handler,
        )
    )

    log.info("Watermark bot started")

    app.run_polling(
        drop_pending_updates=False,
        bootstrap_retries=-1,
    )


if __name__ == "__main__":
    main()
