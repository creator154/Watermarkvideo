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

FONT = "/usr/share/fonts/truetype/dejavu/DejaVuSerif.ttf"

pending = {}
busy = set()
sem = asyncio.Semaphore(1)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "🎬 Welcome to Watermark Bot!\n\n"
        "1. Send your video.\n"
        "2. Send your watermark text.\n"
        "3. Get your watermarked video.\n\n"
        "✨ Golden transparent watermark\n\n"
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
        await msg.reply_text("⏳ Please wait, processing chal rahi hai.")
        return

    media = msg.video or msg.document

    if not media:
        return

    pending[uid] = media.file_id

    await msg.reply_text(
        "✅ Video received!\n\n"
        "✍️ Ab watermark ka text bhejo.\n\n"
        "Example: Sumit Study"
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
    scale = 3
    base = min(width, height)
    size = max(10, int(base * 0.022))

    while True:
        font = ImageFont.truetype(FONT, size * scale)
        bbox = font.getbbox(text)

        tw = bbox[2] - bbox[0]
        th = bbox[3] - bbox[1]

        if tw <= width * 0.23 * scale or size <= 8:
            break

        size -= 1

    pad = 3 * scale
    line_h = max(3, int(size * 0.25)) * scale

    w = tw + pad * 2
    h = th + pad * 2 + line_h

    # Completely transparent background.
    image = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)

    x = pad - bbox[0]
    y = pad - bbox[1]

    # Subtle shadow for readability.
    draw.text(
        (x + scale // 2, y + scale // 2),
        text,
        font=font,
        fill=(35, 27, 15, 85)
    )

    # Metallic gold text mask.
    mask = Image.new("L", (w, h), 0)

    ImageDraw.Draw(mask).text(
        (x, y),
        text,
        font=font,
        fill=175
    )

    gold = Image.new("RGBA", (w, h))
    gd = ImageDraw.Draw(gold)

    # Soft golden gradient.
    for yy in range(h):
        t = min(1, max(0, (yy - pad) / max(1, th)))

        r = int(255 - 55 * t)
        g = int(224 - 75 * t)
        b = int(145 - 85 * t)

        gd.line(
            (0, yy, w, yy),
            fill=(r, g, b, 255)
        )

    gold.putalpha(mask)
    image = Image.alpha_composite(image, gold)

    draw = ImageDraw.Draw(image)

    # Thin golden curved underline.
    curved_line(
        draw,
        w * 0.12,
        w * 0.88,
        pad + th + line_h * 0.65,
        line_h * 0.25,
        max(1, size * 0.05) * scale,
        (225, 180, 80, 125)
    )

    image.resize(
        (
            max(1, round(w / scale)),
            max(1, round(h / scale))
        ),
        Image.Resampling.LANCZOS
    ).save(output_path)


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
                f"alpha=straight:format=auto,"
                f"format=yuv420p[v]"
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
