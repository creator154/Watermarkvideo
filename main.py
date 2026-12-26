import asyncio, os, shutil, tempfile, logging
from pathlib import Path
from telegram import Update
from telegram.ext import Application, CommandHandler, MessageHandler, ContextTypes, filters

logging.basicConfig(level=logging.INFO)
logging.getLogger('httpx').setLevel(logging.WARNING)
TOKEN = os.environ['BOT_TOKEN']
API_ID = os.environ['TELEGRAM_API_ID']
API_HASH = os.environ['TELEGRAM_API_HASH']
pending = {}
busy = set()
sem = asyncio.Semaphore(1)

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text('Video bhejo (Telegram aur server ki limit ke andar). Phir main watermark text ya PNG logo poochunga. /cancel se pending video cancel karo.')

async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    pending.pop(uid, None)
    await update.message.reply_text('Pending video cancel ho gaya. Processing chal rahi ho to woh complete hogi.')

async def media(update: Update, context: ContextTypes.DEFAULT_TYPE):
    m = update.message; uid = update.effective_user.id
    if uid in busy:
        await m.reply_text('Pichhli video process ho rahi hai. Thoda wait karo.')
        return
    obj = m.video or m.document
    if m.video or (m.document and (m.document.mime_type or '').startswith('video/')):
        pending[uid] = obj.file_id
        await m.reply_text('Is video par kya watermark lagana hai? Text bhejo ya transparent PNG logo File ke roop mein bhejo.')
        return
    if uid not in pending:
        await m.reply_text('Pehle video bhejo.'); return
    if m.document and (m.document.mime_type or '') == 'image/png':
        mark = ('png', m.document.file_id)
    elif m.text:
        if len(m.text) > 100:
            await m.reply_text('Text 100 characters tak rakho.'); return
        mark = ('text', m.text)
    else:
        await m.reply_text('Text ya PNG file bhejo.'); return
    video = pending.pop(uid)
    busy.add(uid)
    await m.reply_text('Watermark lag raha hai. Badi video mein time lag sakta hai.')
    context.application.create_task(process(context.bot, m.chat_id, uid, video, mark))

async def get_local(bot, file_id, target):
    f = await bot.get_file(file_id)
    src = Path(f.file_path)
    if not src.is_file():
        raise RuntimeError('Local Bot API file path unavailable')
    shutil.copyfile(src, target)

async def process(bot, chat, uid, video, mark):
    try:
        async with sem:
            with tempfile.TemporaryDirectory() as d:
                inp, out = f'{d}/input', f'{d}/output.mp4'
                await get_local(bot, video, inp)
                cmd = ['ffmpeg','-hide_banner','-loglevel','error','-y','-i',inp]
                if mark[0] == 'png':
                    logo = f'{d}/logo.png'
                    await get_local(bot, mark[1], logo)
                    cmd += ['-i',logo,'-filter_complex_threads','1','-filter_complex',"[1:v]scale=240:-1,format=rgba,colorchannelmixer=aa=0.65[wm];[0:v][wm]overlay=main_w-overlay_w-20:main_h-overlay_h-20[v]",'-map','[v]']
                else:
                    p = Path(d)/'text.txt'; p.write_text(mark[1], encoding='utf-8')
                    cmd += ['-vf',f"drawtext=fontfile=/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf:textfile={p}:expansion=none:fontsize=h/28:fontcolor=white@0.65:shadowcolor=black@0.4:shadowx=1:shadowy=1:x=w-tw-20:y=h-th-20",'-map','0:v:0']
                cmd += ['-map','0:a?','-c:v','libx264','-preset','veryfast','-crf','23','-pix_fmt','yuv420p','-threads','2','-c:a','aac','-b:a','128k','-movflags','+faststart',out]
                proc = await asyncio.create_subprocess_exec(*cmd, stderr=asyncio.subprocess.PIPE)
                _, err = await proc.communicate()
                if proc.returncode: raise RuntimeError(err.decode(errors='replace')[-1000:])
                if os.path.getsize(out) > 2_000_000_000:
                    await bot.send_message(chat, 'Output Telegram upload limit se bada hai.'); return
                await bot.send_video(chat, video='file://' + out, supports_streaming=True, read_timeout=600, write_timeout=600)
    except Exception:
        logging.exception('Processing failed')
        await bot.send_message(chat, 'Video process nahi hui. Heroku logs aur storage check karein.')
    finally:
        busy.discard(uid)

async def ready(app):
    for _ in range(60):
        try:
            await app.bot.get_me(); return
        except Exception:
            await asyncio.sleep(2)
    raise RuntimeError('Local Bot API server not ready')

if __name__ == '__main__':
    os.makedirs('/tmp/telegram', exist_ok=True)
    import subprocess
    server = subprocess.Popen(['telegram-bot-api',f'--api-id={API_ID}',f'--api-hash={API_HASH}', '--local','--http-ip-address=127.0.0.1','--http-port=8081','--dir=/tmp/telegram','--temp-dir=/tmp/telegram'])
    try:
        app = Application.builder().token(TOKEN).base_url('http://127.0.0.1:8081/bot').base_file_url('http://127.0.0.1:8081/file/bot').local_mode(True).post_init(ready).build()
        app.add_handler(CommandHandler('start', start))
        app.add_handler(CommandHandler('cancel', cancel))
        app.add_handler(MessageHandler((filters.VIDEO | filters.Document.ALL | (filters.TEXT & ~filters.COMMAND)), media))
        app.run_polling(drop_pending_updates=True)
    finally:
        server.terminate()
