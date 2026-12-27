import os
import asyncio
import logging
import tempfile
import shutil
import json
from pathlib import Path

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

pending = {}
busy = set()
sem = asyncio.Semaphore(1)

FONT = "/usr/share/fonts/truetype/dejavu/DejaVuSans-BoldOblique.ttf"


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "🎬 Welcome to Watermark Bot!\n\n"
        "1. Send your video.\n"
        "2. Send your watermark text.\n"
        "3. Get your watermarked video.\n\n"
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
        await msg.reply_text("⏳ Please wait, video processing chal rahi hai.")
        return

    media = msg.video or msg.document

    if not media:
        return

    pending[uid] = media.file_id

    await msg.reply_text(
        "✅ Video received!\n\n"
        "✍️ Ab watermark ka text bhejo."
    )


def escape_drawtext(value):
    return (
        value.replace("\\", "\\\\")
        .replace("'", "’")
        .replace(":", "\\:")
        .replace("%", "\\%")
        .replace("\n", " ")
        .replace("\r", " ")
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

    text = msg.text.strip()

    if not text or len(text) > 80:
        await msg.reply_text("Watermark text 1 se 80 characters tak rakho.")
        return

    file_id = pending.pop(uid)
    busy.add(uid)

    status = await msg.reply_text(
        "⏳ Video processing start ho rahi hai...\n"
        "Please wait."
    )

    temp_dir = tempfile.mkdtemp(prefix="watermark_")

    try:
        async with sem:
            source = Path(temp_dir) / "input.mp4"
            output = Path(temp_dir) / "watermarked.mp4"
            textfile = Path(temp_dir) / "watermark.txt"

            tg_file = await context.bot.get_file(file_id)
            await tg_file.download_to_drive(custom_path=source)

            width, height = await video_info(source)

            # Size automatically adjusts to video resolution.
            base = min(width, height)
            fontsize = max(16, int(base * 0.042))
            margin = max(10, int(base * 0.025))
            padding = max(6, int(fontsize * 0.24))

            # Keep longer watermarks within the video.
            estimated_width = len(text) * fontsize * 0.68
            available_width = width - 2 * (margin + padding)

            if estimated_width > available_width:
                fontsize = max(
                    12,
                    int(fontsize * available_width / estimated_width)
                )

            textfile.write_text(text, encoding="utf-8")

            font = FONT
            if not os.path.exists(font):
                font = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"

            # White rectangular background, navy bold text.
            # No image, no rounded corners, no outline.
            vf = (
                f"drawtext=fontfile='{font}':"
                f"textfile='{textfile}':"
                f"expansion=none:"
                f"fontsize={fontsize}:"
                f"fontcolor=0x102A56:"
                f"box=1:"
                f"boxcolor=white@0.95:"
                f"boxborderw={padding}:"
                f"x={margin + padding}:"
                f"y={margin + padding}"
            )

            await run_process(
                "ffmpeg",
                "-y",
                "-i", str(source),
                "-vf", vf,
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

            await status.edit_text("📤 Video upload ho rahi hai...")

            with open(output, "rb") as video:
                await msg.reply_video(
                    video=video,
                    width=out_w,
                    height=out_h,
                    supports_streaming=True,
                    caption="✅ Watermark successfully added!"
                )

            await status.delete()

    except Exception as e:
        logging.exception("Watermark processing failed")
        await status.edit_text(
            f"❌ Video processing failed.\n\n"
            f"Error: {str(e)[:500]}"
        )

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
