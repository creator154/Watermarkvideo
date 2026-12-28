"""Auto watermark bot. Requires python-telegram-bot 20+, ffmpeg and ffprobe.
Run the local Telegram Bot API server with --local and shared file paths.
Set BOT_TOKEN and run python main.py.
"""
import asyncio
import inspect
from telegram.error import BadRequest
import base64
import json
import logging
import os
import tempfile
from pathlib import Path
from urllib.parse import unquote, urlparse

from telegram import InputFile
from telegram.ext import Application, CommandHandler, MessageHandler, filters

LOCAL_API = os.getenv("LOCAL_API", "http://127.0.0.1:8081").rstrip("/")
WIDTH_RATIO = 0.15
OPACITY = 0.65
MARGIN = 0.02
slot = asyncio.Semaphore(1)
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)


async def run(*args):
    proc = await asyncio.create_subprocess_exec(
        *map(str, args), stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(), 7200)
    except (asyncio.TimeoutError, asyncio.CancelledError):
        if proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
        await proc.communicate()
        raise
    if proc.returncode:
        raise RuntimeError(err.decode(errors="replace")[-1500:])
    return out


class SizeLimitError(Exception):
    pass


async def render(src, dst):
    src = Path(src)
    info = json.loads(await run(
        "ffprobe", "-v", "error", "-select_streams", "V:0",
        "-show_streams", "-show_format", "-of", "json", src
    ))
    if not info.get("streams"):
        raise ValueError("Missing video stream")
    stream = info["streams"][0]
    w, h = stream["width"], stream["height"]
    rotation = next((s["rotation"] for s in stream.get("side_data_list", [])
                     if "rotation" in s), stream.get("tags", {}).get("rotate", 0))
    sar = stream.get("sample_aspect_ratio") or "1:1"
    a, b = map(int, sar.split(":")) if ":" in sar else (1, 1)
    if a <= 0 or b <= 0:
        a = b = 1
    if int(float(rotation)) % 180 == 90:
        w, h = h, w
        a, b = b, a
    # Preserve the displayed shape even in players that ignore pixel aspect ratio.
    w = max(2, round(w * a / b / 2) * 2)
    h = max(2, round(h / 2) * 2)
    if max(w, h) > 16384 or w * h > 67108864:
        raise ValueError("Invalid display size")
    size = max(2, round(min(w * WIDTH_RATIO, h * 0.65, 968) / 2) * 2)
    x, y = (max(2, round(n * MARGIN / 2) * 2) for n in (w, h))
    logo = dst.parent / "logo.png"
    logo.write_bytes(base64.b64decode(LOGO))
    graph = (
        f"[0:{stream['index']}]scale={w}:{h}:flags=lanczos,setsar=1[base];"
        f"[1:v]format=rgba,scale={size}:-2:flags=lanczos,format=rgba,"
        f"colorchannelmixer=aa={OPACITY}[mark];"
        f"[base][mark]overlay=x={x}:y={y}:eof_action=repeat:repeatlast=1[v]"
    )
    duration = float(info["format"].get("duration") or stream.get("duration") or 0)
    if duration <= 0:
        raise ValueError("Unknown input duration")
    original = src.stat().st_size
    # Reserve space for MP4 metadata and packet tables. Never truncate the video.
    limit = original * 115 // 100
    budget = int(limit * 8 * 0.97 / duration)
    audio = json.loads(await run(
        "ffprobe", "-v", "error", "-select_streams", "a:0",
        "-show_entries", "stream=codec_name,bit_rate,channels", "-of", "json", src
    )).get("streams", [])
    track = audio[0] if audio else {}
    audio_rate = 0
    audio_args = ["-an"]
    if audio:
        channels = min(2, track.get("channels") or 2)
        audio_rate = min(96000 if channels == 2 else 64000, max(24000, budget // 4))
        rate = int(track.get("bit_rate") or 0)
        if track.get("codec_name") == "aac" and 0 < rate <= min(192000, budget * 0.40):
            audio_args = ["-c:a", "copy"]
            audio_rate = rate
        else:
            if audio_rate < 48000:
                channels = 1
            audio_args = ["-c:a", "aac", "-ac", str(channels), "-b:a", str(audio_rate)]
    video_rate = max(16000, budget - audio_rate)
    # First pass measures scene complexity. Keep statistics isolated per job.
    common = [
        "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
        "-threads", "2", "-i", src, "-i", logo,
        "-filter_complex_threads", "2", "-filter_complex", graph,
        "-map", "[v]", "-c:v", "libx264", "-preset", "fast",
        "-threads", "2", "-pix_fmt", "yuv420p", "-fps_mode", "passthrough",
        "-passlogfile", dst.parent / "x264stats",
    ]
    await run(*common, "-b:v", video_rate, "-pass", "1", "-an", "-f", "null", os.devnull)
    for attempt in range(3):
        logging.info("Final pass %d, video %d bps, maximum %d bytes",
                     attempt + 1, video_rate, limit)
        await run(*common, "-b:v", video_rate, "-pass", "2",
                  "-map", "0:a:0?", *audio_args, "-movflags", "+faststart", dst)
        actual = dst.stat().st_size
        if actual <= limit:
            break
        excess_bps = int((actual - limit) * 8 / duration)
        video_rate = max(16000, int((video_rate - excess_bps) * 0.95))
    else:
        raise SizeLimitError

    probe = json.loads(await run(
        "ffprobe", "-v", "error", "-select_streams", "v:0",
        "-show_entries", "stream=width,height:format=duration", "-of", "json", dst
    ))
    result = probe["streams"][0]
    if (result["width"], result["height"]) != (w, h):
        raise RuntimeError("Unexpected output resolution")
    seconds = float(probe["format"]["duration"])
    if seconds <= 0:
        raise ValueError("Invalid output duration")
    logging.info("Rendered %dx%d, %.2f seconds", w, h, seconds)
    return w, h, seconds


async def preview(dst, seconds, cover=False):
    edge = 1280 if cover else 320
    limit = 5000000 if cover else 200000
    # Send JPEG bytes as a multipart attachment even in local API mode.
    for seek in (min(12, seconds * 0.15), 0):
        try:
            jpg = await run(
                "ffmpeg", "-nostdin", "-v", "error", "-ss", str(seek),
                "-i", dst, "-map", "0:v:0", "-frames:v", "1",
                "-vf", f"scale={edge}:{edge}:force_original_aspect_ratio=decrease:force_divisible_by=2,setsar=1",
                "-c:v", "mjpeg", "-q:v", "3", "-f", "image2pipe", "pipe:1"
            )
            if jpg.startswith(b"\xff\xd8") and len(jpg) < limit:
                return InputFile(jpg, filename="cover.jpg" if cover else "preview.jpg", attach=True)
        except RuntimeError:
            logging.warning("Frame extraction failed at %s", seek)
    logging.warning("Preview image unavailable")
    return None


async def start(update, context):
    await update.effective_message.reply_text(
        "🎬 Bas video bhejo. SUMIT TRIPATHI logo automatically lag jayega."
    )


async def edit(status, text):
    try:
        await status.edit_text(text)
    except Exception:
        logging.warning("Could not update progress")


async def process(bot, msg, file_id, status):
    try:
        async with slot:
            with tempfile.TemporaryDirectory(prefix="watermark_") as folder:
                root = Path(folder).resolve()
                await edit(status, "📥 Video download ho rahi hai…")
                media = await bot.get_file(file_id)
                path = str(media.file_path or "")
                if path.startswith("file://"):
                    path = unquote(urlparse(path).path)
                if path and Path(path).is_absolute() and Path(path).is_file():
                    src = Path(path)
                else:
                    src = await media.download_to_drive(custom_path=root / "input.mp4")
                dst = root / "output.mp4"
                await edit(status, "🎬 Watermark lag raha hai (2-pass encoding)…")
                width, height, seconds = await render(src, dst)
                thumb = await preview(dst, seconds)
                await edit(status, "📤 Video upload ho rahi hai…")
                upload = dict(
                    chat_id=msg.chat_id, video=dst.as_uri(), supports_streaming=True,
                    width=width, height=height, duration=max(1, round(seconds)),
                    thumbnail=thumb,
                    message_thread_id=msg.message_thread_id if msg.is_topic_message else None,
                    read_timeout=1800, write_timeout=1800,
                    connect_timeout=60, pool_timeout=60
                )
                if "cover" in inspect.signature(bot.send_video).parameters:
                    cover = await preview(dst, seconds, cover=True)
                    if cover:
                        upload["cover"] = cover
                else:
                    logging.warning("Video cover needs a newer python-telegram-bot")
                try:
                    sent = await bot.send_video(**upload)
                except BadRequest as exc:
                    if "cover" not in upload or not any(
                        key in str(exc).lower() for key in ("cover", "photo", "image")
                    ):
                        raise
                    logging.warning("Cover rejected, retrying with thumbnail only")
                    upload.pop("cover")
                    sent = await bot.send_video(**upload)
                if sent.video:
                    logging.info("Telegram video %sx%s, cover=%s", sent.video.width,
                                 sent.video.height, bool(getattr(sent.video, "cover", None)))
                await edit(status, f"✅ Done • {min(width,height)}p • {src.stat().st_size / 1048576:.1f} → {dst.stat().st_size / 1048576:.1f} MB")
    except SizeLimitError:
        await edit(status, "15% size limit mein video fit nahi hui. Badi file upload nahi ki gayi.")
    except Exception:
        logging.exception("Video processing failed")
        await edit(status, "❌ Video process ya upload nahi ho payi. Bot logs check karein.")


async def receive(update, context):
    msg = update.effective_message
    media = msg.video or msg.document
    if not media:
        return
    if msg.document and not (
        (media.mime_type or "").startswith("video/") or
        (media.file_name or "").lower().endswith((".mp4", ".mov", ".mkv", ".avi", ".webm", ".m4v"))
    ):
        await msg.reply_text("🎬 Video file bhejo.")
        return
    status = await msg.reply_text("⏳ Video queue mein hai…")
    context.application.create_task(process(context.bot, msg, media.file_id, status))


def build_app():
    app = (Application.builder().token(os.environ["BOT_TOKEN"])
           .base_url(f"{LOCAL_API}/bot").base_file_url(f"{LOCAL_API}/file/bot")
           .local_mode(True).read_timeout(1800).write_timeout(1800).build())
    app.add_handler(CommandHandler("start", start))
    app.add_handler(MessageHandler(filters.VIDEO | filters.Document.ALL, receive))
    return app


# Original SUMIT TRIPATHI lettering and underline, transparent PNG.
LOGO = b"""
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
jUaj0Wg0Go1GMYFsNBqNRqPRaDQajUbjf2gC2Wg0Go1Go9FoNBqNxownZvyZ6MNLIH8l4yUZL8p4
ccarS7wq55U5r8h4ecbLMl6a85KcF9fwwowXZDy/hhfkvDDnRRVWv+uSBhZ2XFbh5Q0sfn5phW3l
aLLl0sqzrmjhlQ0sfl6u17pyNZWnjeXvq5avWo9N9ddWpisanllmtZ6r9R1S723tofq95XdT1H+5
LV9Z+j94dYXXNLDaN8p9pFonXXVQVw8+bGobV9TY1VWu6s+rrJavqf8XY0jR58v9/nsltvX9tvda
lLN4Z1329mFbn/RhXVuua+MX1fy8qd81jRvltutTprZxp67fDmV1XAgdF7v6k+/zQuuqq/+2vSOf
+m/7fp8+3zSuFX3C5/k+4/blLc9oGk+uls39qKttNY1l1TqtjlvX5uwam8tl7+rPXf23bp7y9Veq
5WxqO77tv25MabOjWtaucaZpHgmZL+vaQ7VN1M3bde+jPLfU+ZN1c0ldvRRjbVP/DZkP695Vl3/k
y6ZxMnS8L9txaaUeu+bfah3WMdRvq3sfTT5Neezpmufr3kNdf/f1par1WLTptjm1rR349jPf+anL
z+7y49vsqPP1+vipXb5qW/su3jO/+/OMfxV9dArkfTP+NOMzGZ/L+e8S/5Xz5RKr//dSzhdr+M+M
z5e+u8znc/4z5wsVVr/rpQZW7Sr47wbWlamrHE22vFx5VhfKNjQ9t6lcTeVp478qz6h7TsGm+vMt
U7V+m+q5Wu6Qem9rD03fW227VTua6rervNVy1tVfVx3U2evDLtvb+kFTebr6S1e/gfTbos+X+/0/
Smzr+23vNbR/h7Kunqp9tYt1bbmujb9Q83Of9tvUdtvYZXPf+gp5tk9b7qpP3/FqSHt4WTa/p6JN
l9tq11jt21/69PmQvh8yzzXNvy91PK+Muv7i20aa5h3feaj82ZD2H9J/2+rNd36qlrPtfbW1/7ox
pc2OpvbjOy5U7fWZL8vtwXeMaCp/eW6p8yfr5pK6eqm2Z99xxNd/9PFrQufxPv2prQ6Leuyaf5vG
hjY/vYt170Njnm9rRy83fKbtHUjlWQW6xpS+47gvfcf5pvG0QFt9asxXTeUN9Wn/XmO7Fn4lHQL5
oPxDBoPBYDAYDAaDwWAwLBmdAvnAjPdPZp7BYDAYDAaDwWAwGAzjAIH8GjGBbDAYDAaDwWAwGAyG
FYcJZIPBYDAYDAaDwWAwGDLcISaQDQaDwWAwGAwGg8FgMIFsMBgMBoPBYDAYDAYDMIFsMBgMBoPB
YDAYDAaDmEA2GAwGg8FgMBgMBoPhP9gQD4H8m6msMxgMBoPBYDAYDAaDYSRsiIdAvncq6wwGg8Fg
MBgMBoPBYBgB/854p3gI5HumstBgMBgMBoPBYDAYDIYR8K+MvxYTyAaDwWAwGAwGg8FgWHEgkO+S
DoF8QMa7p7LQYDAYDAaDwWAwGAyGEWAC2WAwGAwGg8FgMBgMBvEUyK/NP2QwGAwGg8FgMBgMBsNS
YQLZYDAYDAaDwWAwGAwGMYFsMBgMBoPBYDAYDAbDf+AlkPcRdw/ycxMZaTAYDAaDwWAwGAwGQ2y8
JO4Gp9dJh0D+TcZ/TGSkwWAwGAwGg8FgMBgMscEO8v0Z95cOgXxzxgczPpbx0fzPMv9U4a4Kqz8P
ZfX7fNn1fY938IkKn5yIfx7I8nc93uOd9K3/LpbruSjnEyUbu95HFx8vfVdomevK3dVeYnFoPU/V
/3zrLXX7h3Jq+6duf1Nz6vrv+8zymFeMj09V+KTsOdal+P666rVrfB/SZotnFb7KoyWW/ZddAd/R
xHK5yu+s/N6errCYn0PntpC5r6n8Xezy80L7Teg7rPpddb5N2V+osu3dz6H8GmP2kDoYWv6mevCp
l6Z3P2T8K393iF891H8f2pdX/fl92n/b2PFE5TPVzxbtirZ7e8a9pUMgn5rxjIznZNyecUeFZ1d4
ToXVn4ey+n2+rH4Ptp6V8cyM3/HgmRWeNRG3D2T1e5rem3b9+3BHycayfTz33ArPC2Txe33bYdXW
qj1jcWgdT9X/fOstdfuXXv+x29/UnLr++z63Os9ur7A8jre951Trv9o+u8bxPm22WpfVOix8gTMq
LPsAdXNnEwv/ouoz1P1+uR76zG++c19b+dvY5efFnD/L769sd51ftKPheV3vPuXya43ZQ+pgaPl9
x8++9vcZ/8r+pi+rOiCUPlojRIes2vOrY7MPq7YX75L3Xx5vv5vxexnPz3hBzgtz8vfTM75SWgTy
K/IPlLl3icX/bcm5V83vN3GvnFtqvrfuGX25pYW+toawXKYqQ+qn7rua6qhg6Dswpsu9Kmxrx336
n9FoNK4ifcbTYtyd2lZjvDbgQx9/sa491fnNKc3RbWXW/L6uftbms8fqg77+lAaHaJYh72LI8331
U6zyazy/TbeGcI+6nbrTGo1Go9FoNBqNRqPRmAQnN8BoNBqNRqPRaDQajcYUOLkBRqPRaDQajUaj
0Wg0psD/B96s35ZAHgi1AAAAAElFTkSuQmCC
"""

if __name__ == "__main__":
    build_app().run_polling(drop_pending_updates=True)
