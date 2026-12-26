import asyncio
import os
import shutil
import tempfile
import logging
import subprocess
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

# ---------------- CONFIG ----------------

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s"
)

logging.getLogger("httpx").setLevel(logging.WARNING)

TOKEN = os.environ["BOT_TOKEN"]
API_ID = os.environ["TELEGRAM_API_ID"]
API_HASH = os.environ["TELEGRAM_API_HASH"]

BOT_API = "/usr/local/bin/telegram-bot-api"

pending = {}
busy = set()
sem = asyncio.Semaphore(1)


# ---------------- START ----------------

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "Namaste! 👋\n\n"
        "Video bhejo. Uske baad watermark text "
        "ya transparent PNG logo bhejo.\n\n"
        "Watermark upar right side mein lagega.\n\n"
        "/cancel - Pending video cancel karne ke liye."
    )


# ---------------- CANCEL ----------------

async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    pending.pop(uid, None)

    await update.message.reply_text(
        "Pending video cancel ho gaya."
    )


# ---------------- MEDIA HANDLER ----------------

async def media(update: Update, context: ContextTypes.DEFAULT_TYPE):
    m = update.message
    uid = update.effective_user.id

    if uid in busy:
        await m.reply_text(
            "Aapki pichhli video process ho rahi hai. "
            "Kripya wait karein."
        )
        return

    obj = m.video or m.document

    # VIDEO RECEIVED

    if m.video or (
        m.document and
        (m.document.mime_type or "").startswith("video/")
    ):
        pending[uid] = obj.file_id

        await m.reply_text(
            "Video mil gayi! ✅\n\n"
            "Ab watermark text bhejo ya transparent PNG "
            "logo File ke roop mein bhejo."
        )
        return

    if uid not in pending:
        await m.reply_text("Pehle video bhejo.")
        return

    # PNG WATERMARK

    if m.document and (m.document.mime_type or "") == "image/png":
        mark = ("png", m.document.file_id)

    # TEXT WATERMARK

    elif m.text:
        if len(m.text) > 100:
            await m.reply_text(
                "Watermark text 100 characters tak rakho."
            )
            return

        mark = ("text", m.text)

    else:
        await m.reply_text(
            "Watermark ke liye text ya PNG file bhejo."
        )
        return

    video = pending.pop(uid)
    busy.add(uid)

    await m.reply_text(
        "Watermark lag raha hai... ⏳\n\n"
        "Watermark upar right side mein lagega. "
        "Kripya wait karein."
    )

    context.application.create_task(
        process(context.bot, m.chat_id, uid, video, mark)
    )


# ---------------- DOWNLOAD ----------------

async def get_local(bot, file_id, target):
    f = await bot.get_file(
        file_id,
        read_timeout=600,
        write_timeout=600,
        connect_timeout=60,
        pool_timeout=60
    )

    src = Path(f.file_path)

    if not src.is_file():
        raise RuntimeError("Local Bot API file path unavailable")

    await asyncio.to_thread(shutil.copyfile, src, target)


# ---------------- VIDEO PROCESSING ----------------

async def process(bot, chat, uid, video, mark):
    try:
        async with sem:
            with tempfile.TemporaryDirectory() as d:
                inp = f"{d}/input"
                out = f"{d}/output.mp4"

                logging.info("Downloading video")
                await get_local(bot, video, inp)
                logging.info("Video downloaded successfully")

                cmd = [
                    "ffmpeg",
                    "-hide_banner",
                    "-loglevel", "error",
                    "-y",
                    "-i", inp
                ]

                # PNG WATERMARK - TOP RIGHT

                if mark[0] == "png":
                    logo = f"{d}/logo.png"
                    await get_local(bot, mark[1], logo)

                    cmd += [
                        "-i", logo,
                        "-filter_complex_threads", "1",
                        "-filter_complex",
                        "[1:v]scale=240:-1,format=rgba[wm];"
                        "[0:v][wm]overlay=main_w-overlay_w-40:40[v]",
                        "-map", "[v]"
                    ]

                # BOLD TEXT WATERMARK - TOP RIGHT

                else:
                    p = Path(d) / "text.txt"
                    p.write_text(mark[1], encoding="utf-8")

                    cmd += [
                        "-vf",
                        "drawtext=fontfile=/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf:"
                        f"textfile={p}:expansion=none:"
                        "fontsize=h/20:"
                        "fontcolor=white:"
                        "borderw=2:bordercolor=black:"
                        "shadowcolor=black@0.5:"
                        "shadowx=2:shadowy=2:"
                        "x=w-tw-40:y=40",
                        "-map", "0:v:0"
                    ]

                # FAST OUTPUT SETTINGS

                cmd += [
                    "-map", "0:a?",
                    "-c:v", "libx264",
                    "-preset", "ultrafast",
                    "-crf", "28",
                    "-pix_fmt", "yuv420p",
                    "-threads", "4",
                    "-c:a", "aac",
                    "-b:a", "128k",
                    "-movflags", "+faststart",
                    out
                ]

                logging.info("Starting FFmpeg")

                proc = await asyncio.create_subprocess_exec(
                    *cmd,
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.PIPE
                )

                _, err = await proc.communicate()

                if proc.returncode != 0:
                    raise RuntimeError(
                        err.decode(errors="replace")[-2000:]
                    )

                logging.info("FFmpeg completed successfully")

                if not os.path.exists(out):
                    raise RuntimeError("Output video not created")

                size = os.path.getsize(out)

                if size == 0:
                    raise RuntimeError("Output video is empty")

                if size > 2_000_000_000:
                    await bot.send_message(
                        chat,
                        "Output video 2GB se badi hai."
                    )
                    return

                logging.info("Uploading processed video")

                with open(out, "rb") as f:
                    await bot.send_video(
                        chat,
                        video=f,
                        supports_streaming=True,
                        read_timeout=600,
                        write_timeout=600,
                        connect_timeout=60,
                        pool_timeout=60
                    )

                logging.info("Video sent successfully")

    except Exception:
        logging.exception("Video processing failed")

        try:
            await bot.send_message(
                chat,
                "Video process nahi hui. Kripya dobara try karein."
            )
        except Exception:
            logging.exception("Error message could not be sent")

    finally:
        busy.discard(uid)


# ---------------- BOT API READY ----------------

async def ready(app):
    for _ in range(60):
        if server.poll() is not None:
            raise RuntimeError(
                f"Telegram Bot API server exited: {server.returncode}"
            )

        try:
            await app.bot.get_me(
                read_timeout=60,
                connect_timeout=30
            )
            logging.info("Local Telegram Bot API connected")
            return

        except Exception:
            await asyncio.sleep(2)

    raise RuntimeError("Local Bot API server not ready")


# ---------------- MAIN ----------------

if __name__ == "__main__":
    os.makedirs("/tmp/telegram", exist_ok=True)

    if not os.path.isfile(BOT_API):
        raise FileNotFoundError(
            f"Telegram Bot API executable not found: {BOT_API}"
        )

    server = subprocess.Popen(
        [
            BOT_API,
            f"--api-id={API_ID}",
            f"--api-hash={API_HASH}",
            "--local",
            "--http-ip-address=127.0.0.1",
            "--http-port=8081",
            "--dir=/tmp/telegram",
            "--temp-dir=/tmp/telegram"
        ],
        stdout=subprocess.DEVNULL,
        stderr=None
    )

    try:
        request = HTTPXRequest(
            connection_pool_size=10,
            read_timeout=600,
            write_timeout=600,
            connect_timeout=60,
            pool_timeout=60
        )

        updates_request = HTTPXRequest(
            connection_pool_size=2,
            read_timeout=60,
            write_timeout=30,
            connect_timeout=30,
            pool_timeout=30
        )

        app = (
            Application.builder()
            .token(TOKEN)
            .base_url("http://127.0.0.1:8081/bot")
            .base_file_url("http://127.0.0.1:8081/file/bot")
            .local_mode(True)
            .request(request)
            .get_updates_request(updates_request)
            .post_init(ready)
            .build()
        )

        app.add_handler(CommandHandler("start", start))
        app.add_handler(CommandHandler("cancel", cancel))

        app.add_handler(
            MessageHandler(
                filters.VIDEO |
                filters.Document.ALL |
                (filters.TEXT & ~filters.COMMAND),
                media
            )
        )

        logging.info("Bot starting...")

        app.run_polling(
            drop_pending_updates=True
        )

    finally:
        server.terminate()

        try:
            server.wait(timeout=10)
        except subprocess.TimeoutExpired:
            server.kill()
