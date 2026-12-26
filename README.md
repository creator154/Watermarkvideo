# Telegram watermark bot (no custom input size cap)

Deploy as a Heroku container worker. One processing job at a time; pending state is in memory and lost on restart. No custom input size cap; output subject to Telegram limits and available disk. Text or PNG watermark bottom right at 65% opacity. PNG sent as document. Video re-encoded; audio re-encoded AAC. Test with a small video first. Large jobs require sufficient ephemeral disk, CPU and time; paid plan alone does not guarantee capacity.

## Credentials
1. Create bot with BotFather, get BOT_TOKEN.
2. At https://my.telegram.org create an API application, get api_id and api_hash.
3. Set Heroku Config Vars BOT_TOKEN, TELEGRAM_API_ID, TELEGRAM_API_HASH. Never commit secrets.
4. Before switching from cloud Bot API to local, stop old bot and call cloud logOut once: https://api.telegram.org/bot<BOT_TOKEN>/logOut (replace placeholder privately). Telegram may restrict switching back to cloud for 10 minutes. Do not run multiple instances.

## Deployment
Extract ZIP and upload contents to root of GitHub repo. Set Heroku stack to container and deploy with Heroku GitHub integration (or Heroku CLI container deployment). Enable one worker dyno. Docker build compiles official TDLib Bot API and installs ffmpeg. Check build logs for resource limits. No web process needed. On restart local files are ephemeral. Ensure enough space for API downloads, working copies and encoded output; several GB may be needed. Heroku dyno storage is limited and depends on dyno type. If container build or storage limits are insufficient use a larger dyno or VPS.

Commands: /start, /cancel. Video -> text or PNG document -> output. /cancel clears pending input, not an already running encode. No access control: anyone with bot username can use it; restrict access before public deployment if needed.

Not tested on live Heroku or Telegram. API server build uses upstream default branch; pin a tested revision for production.
