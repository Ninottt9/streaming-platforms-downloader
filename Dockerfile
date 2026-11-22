# spd Telegram bot: Python, ffmpeg and Deno (yt-dlp needs a JS runtime for YouTube).
FROM python:3.12-slim-bookworm

COPY --from=ghcr.io/astral-sh/uv:0.13 /uv /usr/local/bin/uv
COPY --from=denoland/deno:bin /deno /usr/local/bin/deno

RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    PYTHONUNBUFFERED=1 \
    PATH="/app/.venv/bin:$PATH" \
    DATA_DIR=/data \
    DOWNLOAD_DIR=/data/downloads

WORKDIR /app

# Dependencies first, so editing the source does not reinstall them.
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --no-install-project

COPY src ./src
RUN uv sync --locked --no-dev

# yt-dlp breaks when it gets old, so every build takes the newest release
# instead of the locked one. Changing YTDLP_REFRESH (the update script passes
# today's date) makes Docker run this step again instead of reusing its cache.
ARG YTDLP_REFRESH=initial
RUN echo "yt-dlp refresh: ${YTDLP_REFRESH}" \
    && uv pip install --python /app/.venv/bin/python --upgrade \
        "yt-dlp[default,curl-cffi]" bgutil-ytdlp-pot-provider \
    && yt-dlp --version

# Run as an ordinary user; /data holds the cache database, temp files and cookies.
RUN useradd --create-home --uid 1000 spd \
    && mkdir -p /data \
    && chown spd:spd /data
USER spd
ENV DENO_DIR=/home/spd/.cache/deno
VOLUME /data

CMD ["spd-bot"]
