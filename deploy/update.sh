#!/usr/bin/env bash
# Runs ON the server (called by the deploy workflow, or by hand):
#   bash deploy/update.sh <branch>
# Pulls the branch, rebuilds and restarts the bot, then checks that it is alive
# and that a real YouTube download works from this server's IP.
set -euo pipefail
BRANCH="${1:-main}"
cd "$(dirname "$0")/.."

echo "== Updating code to origin/$BRANCH"
git fetch --depth=50 origin "$BRANCH"
git checkout -B "$BRANCH" "origin/$BRANCH"
git reset --hard "origin/$BRANCH"   # .env and data/ are untracked and kept
git log -1 --oneline

if [ ! -f .env ]; then
  echo "ERROR: .env is missing in $(pwd). Copy .env.example to .env and fill it in." >&2
  exit 1
fi

echo "== Rebuilding and restarting"
docker compose up -d --build --remove-orphans
docker image prune -f >/dev/null

echo "== Waiting for the bot to connect to Telegram"
for _ in $(seq 1 30); do
  if docker compose logs --since 2m bot 2>&1 | grep -q "running as @"; then break; fi
  sleep 2
done
docker compose ps
docker compose logs --tail 20 bot
if ! docker compose logs --since 2m bot 2>&1 | grep -q "running as @"; then
  echo "ERROR: the bot did not start (see logs above)." >&2
  exit 1
fi

echo "== Smoke test: cut 5 seconds from a YouTube video on this server"
docker compose exec -T bot sh -c \
  'rm -rf /tmp/smoke && spd cut "https://www.youtube.com/watch?v=jNQXAC9IVRw" "0:01-0:06 Smoke - Test" -o /tmp/smoke && ls -l /tmp/smoke'
echo "== Deploy OK"
