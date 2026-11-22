# Rebuild the image with the newest yt-dlp and restart the bot (Windows).
# Run it by hand when downloads start failing, or from Task Scheduler (see README).
$ErrorActionPreference = "Stop"
Set-Location (Join-Path $PSScriptRoot "..")
$env:YTDLP_REFRESH = Get-Date -Format "yyyy-MM-dd"
docker compose pull pot
docker compose build --pull
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
docker compose up -d
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
docker image prune -f | Out-Null
docker compose exec -T bot yt-dlp --version
