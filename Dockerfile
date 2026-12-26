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
    && rm -rf /var/lib/apt/lists/*

COPY --from=build /build/telegram-bot-api /usr/local/bin/telegram-bot-api

RUN test -x /usr/local/bin/telegram-bot-api

ENV PATH="/usr/local/bin:$PATH"

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY main.py logo.jpg ./

CMD ["python", "-u", "main.py"]
