FROM debian:bookworm AS build

RUN apt-get update && apt-get install -y --no-install-recommends \
    git \
    ca-certificates \
    cmake \
    make \
    g++ \
    build-essential \
    gperf \
    libssl-dev \
    zlib1g-dev \
    && rm -rf /var/lib/apt/lists/*

RUN git clone --recursive --depth 1 \
    https://github.com/tdlib/telegram-bot-api.git /src

RUN cmake -S /src -B /build \
    -DCMAKE_BUILD_TYPE=Release \
    -DCMAKE_MAKE_PROGRAM=/usr/bin/make \
    -DCMAKE_CXX_COMPILER=/usr/bin/g++

RUN cmake --build /build --target telegram-bot-api -j 2

FROM python:3.11-slim-bookworm

RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg \
    libssl3 \
    zlib1g \
    libstdc++6 \
    fonts-dejavu-core \
    curl \
    ca-certificates \
    && rm -rf /var/lib/apt/lists/*

COPY --from=build /build/telegram-bot-api /usr/local/bin/telegram-bot-api

RUN test -x /usr/local/bin/telegram-bot-api

ENV PATH="/usr/local/bin:$PATH"

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY main.py ./

CMD ["sh", "-c", "set -eu; mkdir -p /tmp/telegram-api /tmp/telegram-api-temp; telegram-bot-api --api-id=\"$TELEGRAM_API_ID\" --api-hash=\"$TELEGRAM_API_HASH\" --local --http-ip-address=127.0.0.1 --http-port=8081 --dir=/tmp/telegram-api --temp-dir=/tmp/telegram-api-temp & API_PID=$!; READY=0; for i in $(seq 1 60); do if ! kill -0 \"$API_PID\" 2>/dev/null; then echo 'Telegram API crashed'; exit 1; fi; if curl -s --max-time 2 http://127.0.0.1:8081/ > /dev/null; then READY=1; break; fi; sleep 1; done; if [ \"$READY\" -ne 1 ]; then echo 'Telegram API startup timeout'; kill \"$API_PID\" 2>/dev/null || true; exit 1; fi; echo 'Local Telegram API is ready'; exec python -u main.py"]
