#!/usr/bin/env sh
# Rebuild the image with the newest yt-dlp and restart the bot.
# Run it by hand when downloads start failing, or from cron (see README).
set -eu
cd "$(dirname "$0")/.."
export YTDLP_REFRESH="$(date +%F)"
docker compose pull pot
docker compose build --pull
docker compose up -d
docker image prune -f >/dev/null
docker compose exec -T bot yt-dlp --version
