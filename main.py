import os
import asyncio
import logging
import shutil
import tempfile
import json
from pathlib import Path

from telegram import Update
from telegram.ext import (
    Application, CommandHandler,
    MessageHandler, ContextTypes, filters
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s"
)
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger(__name__)

TOKEN = os.environ["BOT_TOKEN"]
API_ID = os.environ["TELEGRAM_API_ID"]
API_HASH = os.environ["TELEGRAM_API_HASH"]

LOGO = Path(__file__).resolve().parent / "logo.jpg"
API_URL = "http://127.0.0.1:8081"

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
            proc.communicate(), timeout=3600
        )
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        raise RuntimeError("Processing timeout")

    if proc.returncode != 0:
        raise RuntimeError(stderr.decode(errors="replace")[-2000:])
    return stdout


async def probe(path):
    data = await run_cmd(
        "ffprobe", "-v", "error",
        "-show_streams", "-show_format",
        "-of", "json", path
    )
    info = json.loads(data)
    video = next(
        s for s in info["streams"]
        if s["codec_type"] == "video"
        and not s.get("disposition", {}).get("attached_pic")
    )
    return info, video


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "Video bhejo, chhota logo top-left mein lagega.\n"
        "Video ka original size aur shape maintain rahega."
    )


async def receive_video(
    update: Update, context: ContextTypes.DEFAULT_TYPE
):
    msg = update.message
    uid = update.effective_user.id

    if uid in busy:
        await msg.reply_text("Pehle wali video process ho rahi hai.")
        return

    media = msg.video or msg.document
    if not media:
        return

    pending[uid] = media.file_id
    await msg.reply_text(
        "Video mil gayi! Ab watermark ka text bhejo.\n"
        "Sirf logo chahiye to /logo bhejo."
    )


async def process(update, context, text=""):
    msg = update.message
    uid = update.effective_user.id

    if uid in busy:
        await msg.reply_text("Video already process ho rahi hai.")
        return

    file_id = pending.get(uid)
    if not file_id:
        await msg.reply_text("Pehle video bhejo.")
        return

    if not LOGO.exists():
        await msg.reply_text("logo.jpg repo mein nahi mila.")
        return

    busy.add(uid)
    status = await msg.reply_text(
        "⏳ Watermark lag raha hai...\n"
        "Logo top-left mein lagega. Please wait."
    )

    try:
        async with sem:
            with tempfile.TemporaryDirectory() as tmp:
                src = Path(tmp) / "input.mp4"
                out = Path(tmp) / "output.mp4"

                tg_file = await context.bot.get_file(file_id)
                await tg_file.download_to_drive(custom_path=src)

                info, video = await probe(src)
                w = int(video["width"])
                h = int(video["height"])

                # FFmpeg automatically applies phone rotation.
                rotation = 0
                for item in video.get("side_data_list", []):
                    if "rotation" in item:
                        rotation = int(item["rotation"])
                if abs(rotation) % 180 == 90:
                    w, h = h, w

                logo_size = max(24, int(w * 0.08))
                margin = max(6, int(w * 0.012))

                # Square logo, no cropping.
                vf = (
                    f"[1:v]scale={logo_size}:{logo_size},"
                    f"setsar=1[logo];"
                    f"[0:v][logo]overlay={margin}:{margin}:"
                    f"eof_action=repeat[marked]"
                )

                if text:
                    textfile = Path(tmp) / "watermark.txt"
                    textfile.write_text(text[:80], encoding="utf-8")
                    fontsize = max(16, int(w * 0.028))
                    tx = logo_size + margin * 2
                    vf += (
                        f";[marked]drawtext="
                        f"fontfile=/usr/share/fonts/truetype/dejavu/"
                        f"DejaVuSans-Bold.ttf:"
                        f"textfile={textfile}:expansion=none:"
                        f"fontsize={fontsize}:fontcolor=white:"
                        f"borderw=3:bordercolor=black:"
                        f"x={tx}:y={margin}+({logo_size}-text_h)/2"
                        f"[out]"
                    )
                else:
                    vf += ";[marked]null[out]"

                await run_cmd(
                    "ffmpeg", "-y",
                    "-i", src,
                    "-i", LOGO,
                    "-filter_complex_threads", "2",
                    "-filter_complex", vf,
                    "-map", "[out]",
                    "-map", "0:a?",
                    "-c:v", "libx264",
                    "-preset", "ultrafast",
                    "-crf", "28",
                    "-threads", "4",
                    "-pix_fmt", "yuv420p",
                    "-c:a", "copy",
                    "-movflags", "+faststart",
                    out
                )

                result, v = await probe(out)
                duration = max(1, int(float(
                    result["format"].get("duration", 1)
                )))

                with out.open("rb") as f:
                    await context.bot.send_video(
                        chat_id=msg.chat_id,
                        video=f,
                        width=int(v["width"]),
                        height=int(v["height"]),
                        duration=duration,
                        supports_streaming=True,
                        read_timeout=600,
                        write_timeout=600,
                        connect_timeout=60,
                        caption="✅ Watermark complete"
                    )

                pending.pop(uid, None)
                await status.delete()

    except Exception as e:
        log.exception("Video processing failed")
        await msg.reply_text(
            "Video process nahi ho payi. Heroku logs check karo."
        )
    finally:
        busy.discard(uid)


async def logo_command(
    update: Update, context: ContextTypes.DEFAULT_TYPE
):
    await process(update, context)


async def receive_text(
    update: Update, context: ContextTypes.DEFAULT_TYPE
):
    if update.effective_user.id in pending:
        await process(update, context, update.message.text)


async def post_init(app):
    log.info("Bot starting...")


def main():
    # Local Bot API server for large video files.
    api_binary = shutil.which("telegram-bot-api")
    if not api_binary:
        raise RuntimeError("telegram-bot-api binary missing")

    os.makedirs("/tmp/telegram-api", exist_ok=True)

    api_process = None
    import subprocess
    import time
    import socket

    def api_ready():
        try:
            with socket.create_connection(
                ("127.0.0.1", 8081), timeout=1
            ):
                return True
        except OSError:
            return False

    if not api_ready():
        api_process = subprocess.Popen([
            api_binary,
            f"--api-id={API_ID}",
            f"--api-hash={API_HASH}",
            "--local",
            "--http-port=8081",
            "--dir=/tmp/telegram-api"
        ])
        for _ in range(60):
            if api_ready():
                break
            if api_process.poll() is not None:
                raise RuntimeError("Local API server failed")
            time.sleep(1)
        else:
            raise RuntimeError("Local API startup timeout")

    app = (
        Application.builder()
        .token(TOKEN)
        .base_url(API_URL + "/bot")
        .base_file_url(API_URL + "/file/bot")
        .local_mode(True)
        .read_timeout(600)
        .write_timeout(600)
        .post_init(post_init)
        .build()
    )

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("logo", logo_command))
    app.add_handler(MessageHandler(
        filters.VIDEO | filters.Document.VIDEO,
        receive_video
    ))
    app.add_handler(MessageHandler(
        filters.TEXT & ~filters.COMMAND,
        receive_text
    ))

    try:
        app.run_polling(drop_pending_updates=True)
    finally:
        if api_process:
            api_process.terminate()


if __name__ == "__main__":
    main()
