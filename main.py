import os
import asyncio
import logging
import tempfile
import shutil
import json
import math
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
from telegram.request import HTTPXRequest

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s"
)

logging.getLogger("httpx").setLevel(logging.WARNING)

TOKEN = os.environ["BOT_TOKEN"]
LOCAL_API = "http://127.0.0.1:8081"

FONT = (
    "/usr/share/fonts/truetype/dejavu/"
    "DejaVuSans-BoldOblique.ttf"
)

pending = {}
busy = set()
sem = asyncio.Semaphore(1)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "🎬 Welcome to Watermark Bot!\n\n"
        "1. Send your video.\n"
        "2. Send your watermark text.\n"
        "3. Get your watermarked video.\n\n"
        "✨ Bold text with black & yellow curved underline.\n\n"
        "Use /cancel to cancel."
    )


async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id

    if uid in busy:
        await update.message.reply_text(
            "⏳ Video processing chal rahi hai."
        )
        return

    pending.pop(uid, None)

    await update.message.reply_text("❌ Cancelled.")


async def receive_video(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE
):
    uid = update.effective_user.id
    msg = update.message

    if uid in busy:
        await msg.reply_text(
            "⏳ Please wait, video processing chal rahi hai."
        )
        return

    media = msg.video or msg.document

    if not media:
        return

    pending[uid] = media.file_id

    await msg.reply_text(
        "✅ Video received!\n\n"
        "✍️ Ab watermark ka text bhejo.\n\n"
        "Example: SUMIT STUDY"
    )


async def run_process(*args):
    proc = await asyncio.create_subprocess_exec(
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE
    )

    stdout, stderr = await proc.communicate()

    if proc.returncode != 0:
        raise RuntimeError(
            stderr.decode(errors="replace")[-2000:]
        )

    return stdout


async def video_info(path):
    data = await run_process(
        "ffprobe",
        "-v", "error",
        "-select_streams", "v:0",
        "-show_entries", "stream=width,height",
        "-of", "json",
        str(path)
    )

    stream = json.loads(data)["streams"][0]

    return int(stream["width"]), int(stream["height"])


def curved_line(draw, x1, x2, y, rise, thickness, color):
    top = []
    bottom = []

    steps = 100

    for i in range(steps + 1):
        t = i / steps

        x = x1 + (x2 - x1) * t

        curve_y = y - rise * math.sin(math.pi * t)

        taper = math.sin(math.pi * t) ** 0.8

        half = thickness * taper / 2

        top.append((x, curve_y - half))
        bottom.append((x, curve_y + half))

    draw.polygon(top + bottom[::-1], fill=color)


def create_watermark(text, width, height, output_path):
    base = min(width, height)

    font_size = max(16, int(base * 0.045))
    max_width = max(40, int(width * 0.65))

    font_path = FONT

    if not os.path.exists(font_path):
        font_path = (
            "/usr/share/fonts/truetype/dejavu/"
            "DejaVuSans-Bold.ttf"
        )

    while True:
        font = ImageFont.truetype(font_path, font_size)

        bbox = font.getbbox(text)

        text_width = bbox[2] - bbox[0]
        text_height = bbox[3] - bbox[1]

        padding = max(5, int(font_size * 0.22))

        if (
            text_width + padding * 2 <= max_width
            or font_size <= 8
        ):
            break

        font_size -= 1

    line_area = max(12, int(font_size * 0.42))

    logo_width = text_width + padding * 2
    logo_height = (
        text_height + padding * 2 + line_area
    )

    # Supersampling for smooth text and curved lines.
    scale = 3

    image = Image.new(
        "RGB",
        (logo_width * scale, logo_height * scale),
        "white"
    )

    draw = ImageDraw.Draw(image)

    high_font = ImageFont.truetype(
        font_path,
        font_size * scale
    )

    high_bbox = draw.textbbox(
        (0, 0),
        text,
        font=high_font
    )

    x = padding * scale - high_bbox[0]
    y = padding * scale - high_bbox[1]

    draw.text(
        (x, y),
        text,
        font=high_font,
        fill="#000000"
    )

    line_y = (
        padding + text_height + line_area * 0.55
    ) * scale

    # Black curved underline.
    curved_line(
        draw,
        logo_width * 0.08 * scale,
        logo_width * 0.92 * scale,
        line_y,
        line_area * 0.27 * scale,
        max(2, font_size * 0.10) * scale,
        "#000000"
    )

    # Yellow curved accent below black line.
    curved_line(
        draw,
        logo_width * 0.20 * scale,
        logo_width * 0.80 * scale,
        line_y + line_area * 0.32 * scale,
        line_area * 0.22 * scale,
        max(2, font_size * 0.075) * scale,
        "#FFD000"
    )

    image = image.resize(
        (logo_width, logo_height),
        Image.Resampling.LANCZOS
    )

    image.save(output_path)


async def receive_text(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE
):
    uid = update.effective_user.id
    msg = update.message

    if uid in busy:
        await msg.reply_text("⏳ Please wait...")
        return

    if uid not in pending:
        await msg.reply_text("📥 Pehle video bhejo.")
        return

    text = " ".join(msg.text.split())

    if not text or len(text) > 80:
        await msg.reply_text(
            "Watermark text 1 se 80 characters tak rakho."
        )
        return

    file_id = pending.pop(uid)
    busy.add(uid)

    temp_dir = tempfile.mkdtemp(prefix="watermark_")
    status = None

    try:
        status = await msg.reply_text(
            "⏳ Video processing start ho rahi hai...\n"
            "Please wait."
        )

        async with sem:
            source = Path(temp_dir) / "input.mp4"
            output = Path(temp_dir) / "watermarked.mp4"
            watermark = Path(temp_dir) / "watermark.png"

            tg_file = await context.bot.get_file(file_id)

            await tg_file.download_to_drive(
                custom_path=source
            )

            width, height = await video_info(source)

            create_watermark(
                text,
                width,
                height,
                watermark
            )

            margin = max(
                10,
                int(min(width, height) * 0.025)
            )

            overlay_filter = (
                f"[0:v][1:v]overlay="
                f"x={margin}:y={margin}:"
                f"format=auto,format=yuv420p[v]"
            )

            await run_process(
                "ffmpeg",
                "-y",
                "-i", str(source),
                "-i", str(watermark),
                "-filter_complex", overlay_filter,
                "-map", "[v]",
                "-map", "0:a?",
                "-c:v", "libx264",
                "-preset", "ultrafast",
                "-crf", "23",
                "-pix_fmt", "yuv420p",
                "-c:a", "aac",
                "-b:a", "128k",
                "-movflags", "+faststart",
                str(output)
            )

            out_w, out_h = await video_info(output)

            await status.edit_text(
                "📤 Video upload ho rahi hai..."
            )

            with open(output, "rb") as video:
                await msg.reply_video(
                    video=video,
                    width=out_w,
                    height=out_h,
                    supports_streaming=True,
                    caption="✅ Watermark successfully added!"
                )

            try:
                await status.delete()
            except Exception:
                pass

    except Exception as e:
        logging.exception("Watermark processing failed")

        error_message = (
            "❌ Video processing failed.\n\n"
            f"Error: {str(e)[:500]}"
        )

        if status:
            await status.edit_text(error_message)
        else:
            await msg.reply_text(error_message)

    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)
        busy.discard(uid)


def main():
    request = HTTPXRequest(
        connection_pool_size=8,
        connect_timeout=30,
        read_timeout=600,
        write_timeout=600,
        pool_timeout=60
    )

    app = (
        Application.builder()
        .token(TOKEN)
        .base_url(f"{LOCAL_API}/bot")
        .base_file_url(f"{LOCAL_API}/file/bot")
        .request(request)
        .concurrent_updates(8)
        .build()
    )

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("cancel", cancel))

    app.add_handler(
        MessageHandler(
            filters.VIDEO | filters.Document.VIDEO,
            receive_video
        )
    )

    app.add_handler(
        MessageHandler(
            filters.TEXT & ~filters.COMMAND,
            receive_text
        )
    )

    logging.info("Watermark bot started")
    app.run_polling()


if __name__ == "__main__":
    main()
