#!/bin/sh
set -eu

echo "Starting local Telegram Bot API..."

mkdir -p /tmp/telegram-bot-api
mkdir -p /tmp/telegram-bot-api-temp

telegram-bot-api \
    --api-id="${TELEGRAM_API_ID}" \
    --api-hash="${TELEGRAM_API_HASH}" \
    --local \
    --http-ip-address=127.0.0.1 \
    --http-port=8081 \
    --dir=/tmp/telegram-bot-api \
    --temp-dir=/tmp/telegram-bot-api-temp &

API_PID=$!

READY=0

for i in $(seq 1 60); do
    if ! kill -0 "$API_PID" 2>/dev/null; then
        echo "Telegram Bot API crashed."
        exit 1
    fi

    if curl -s --max-time 2 \
        http://127.0.0.1:8081/ > /dev/null; then
        READY=1
        break
    fi

    sleep 1
done

if [ "$READY" -ne 1 ]; then
    echo "Telegram Bot API startup timeout."
    kill "$API_PID" 2>/dev/null || true
    exit 1
fi

echo "Local Telegram Bot API is ready."

exec python -u main.py
