#!/bin/sh
# Deploys the release branch, which CI moves after the tests and the image build pass.
# Runs from cron on the server; the bot keeps running the old version if the build fails.
set -eu
cd "$(dirname "$0")/.."
mkdir -p data
exec 9>data/.update.lock
flock -n 9 || exit 0

notify() {
    PYTHONPATH=src python3 -m daily_brief notify --config config/config.json "$1" || true
}

git fetch -q origin release
new=$(git rev-parse FETCH_HEAD)
[ "$new" = "$(cat data/deployed 2>/dev/null)" ] && exit 0
[ "$new" = "$(cat data/failed 2>/dev/null)" ] && exit 0

git reset -q --hard "$new"
subject=$(git log -1 --format=%s "$new")
if docker compose version >/dev/null 2>&1; then compose="docker compose"; else compose="docker-compose"; fi
if $compose up -d --build >data/update.log 2>&1; then
    echo "$new" >data/deployed
    git log -1 --format='%h · %s (%cd)' --date=format:'%d.%m %H:%M' "$new" >data/version
    rm -f data/failed
    notify "🚀 Versiune nouă: ${subject}"
else
    echo "$new" >data/failed
    notify "⚠️ Deploy eșuat pentru „${subject}”; merge versiunea veche. Detalii în data/update.log pe server."
fi
