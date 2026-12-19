#!/bin/sh
# Deploys the image CI pushed to ECR as :release. Runs from cron on the server, from
# ~/daily-brief, which holds this script, compose.yaml, `image` (the ECR repository URL),
# config/ and data/. When nothing changed, `docker pull` only compares the manifest's hash
# (a request of a few KB); a new version downloads only the layers that changed.
# Each image carries the next compose.yaml and update.sh. If the new version does not stay
# up, the old one keeps running and that image is skipped until CI pushes another.
set -eu
cd "$(dirname "$0")"
PATH="$HOME/.local/bin:$PATH"  # docker-credential-ecr-login
mkdir -p data
exec 9>data/.update.lock
flock -n 9 || exit 0

if docker compose version >/dev/null 2>&1; then compose="docker compose"; else compose="docker-compose"; fi
notify() {
    $compose exec -T daily-brief daily-brief notify "$1" >/dev/null 2>&1 || true
}

image=$(cat image)
docker pull -q "$image:release" >/dev/null
new=$(docker image inspect -f '{{.Id}}' "$image:release")
old=$(docker image inspect -f '{{.Id}}' daily-brief:deployed 2>/dev/null || true)
[ "$new" = "$old" ] && exit 0
[ "$new" = "$(cat data/failed 2>/dev/null)" ] && exit 0

version=$(docker image inspect -f '{{index .Config.Labels "daily-brief.version"}}' "$new")
cid=$(docker create "$new")
docker cp -q "$cid:/app/deploy/compose.yaml" compose.yaml.new
docker cp -q "$cid:/app/deploy/update.sh" update.sh.new
docker rm "$cid" >/dev/null

[ -n "$old" ] && docker tag "$old" daily-brief:previous
docker tag "$new" daily-brief:deployed
running() {
    sleep 20
    [ "$(docker inspect -f '{{.State.Running}} {{.RestartCount}}' "$($compose -f compose.yaml.new ps -q daily-brief)")" = "true 0" ]
}
if $compose -f compose.yaml.new up -d >data/update.log 2>&1 && running; then
    mv compose.yaml.new compose.yaml
    chmod +x update.sh.new
    mv update.sh.new update.sh
    echo "$version" >data/version
    rm -f data/failed
    docker image prune -f >/dev/null
    notify "🚀 Versiune nouă: ${version}"
else
    echo "$new" >data/failed
    rm -f compose.yaml.new update.sh.new
    if [ -n "$old" ]; then
        docker tag "$old" daily-brief:deployed
        $compose up -d >>data/update.log 2>&1 || true
    fi
    notify "⚠️ Deploy eșuat pentru „${version}”; merge versiunea veche. Detalii în data/update.log pe server."
fi
