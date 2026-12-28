#!/usr/bin/env bash
# Shared dev-stack control — the docker compose services of
# docker-compose.yml, behind paseo.json's uniform stack scripts:
#
#   scripts/lane-stack.sh <service> up|stop
#   db:start / db:stop · martin:start / martin:stop · imagor:start / imagor:stop
#   (also tile-router, mapproxy)
#
# Services (docker-compose.yml names):
#   db           django-local-postgis :5432 — postgres 16 + PostGIS 3.5; EVERY
#                lane database lives in it, so `db stop` drops all lanes
#   martin       django-local-martin — vector tiles, NO host port: reachable
#                through the tile-router only
#   tile-router  :8075 — the single tile origin (MARTIN_TILE_URL); `up` also
#                starts martin AND mapproxy (compose depends_on)
#   mapproxy     :8091 — raster facades (/raster/*); `up` also starts db
#   imagor       :8079 — image processing, host network, bind-mounts ./media
#
# MAIN CHECKOUT ONLY (refused elsewhere): compose bind mounts are relative to
# the project directory, so a worktree run would repoint the shared
# containers at the worktree's copies (an empty pgdata makes the dev
# database look wiped). Lane-scoped tiles: scripts/lane-martin.sh
# (paseo.json lane-martin:start / lane-martin:stop).
#
# `up` = `docker compose up -d --wait <service>`: (re)creates the container
# when its image/config changed (a new db image pin, for instance) and
# returns once it runs — a crash-looping container (martin on a too-old
# PostGIS) fails here instead of silently restarting. `stop` never removes
# anything: data volumes and the lane databases survive.
set -euo pipefail

usage() {
    echo "usage: $0 <db|martin|tile-router|mapproxy|imagor> up|stop" >&2
    exit 2
}

SERVICE="${1:-}"
ACTION="${2:-}"
[ $# -eq 2 ] || usage
case "$SERVICE" in
db | martin | tile-router | mapproxy | imagor) ;;
*) usage ;;
esac
case "$ACTION" in
up | stop) ;;
*) usage ;;
esac

source "$(dirname "${BASH_SOURCE[0]}")/lane-infra.sh"
lane_infra_require_main_checkout lane-stack.sh

cd "$(git rev-parse --show-toplevel)"

if [ "$ACTION" = "stop" ]; then
    if [ "$SERVICE" = "db" ]; then
        echo "lane-stack: stopping db — every lane database lives in this container (lane dev servers lose their connection)" >&2
    fi
    exec docker compose stop "$SERVICE"
fi

docker compose up -d --wait --wait-timeout 60 "$SERVICE"

case "$SERVICE" in
db)
    # `up -d --wait` returns on a running container; postgres accepts
    # connections a few seconds later — lanes clone their database right
    # after this (lane-setup.sh → lane-db.sh create).
    for _ in $(seq 1 30); do
        if docker exec django-local-postgis pg_isready -h localhost -q >/dev/null 2>&1; then
            echo "lane-stack: db ready on localhost:5432"
            exit 0
        fi
        sleep 1
    done
    echo "lane-stack: db container is up but not accepting connections within 30s — check: docker logs django-local-postgis" >&2
    exit 1
    ;;
martin)
    echo "lane-stack: martin up (no host port — tiles via the tile-router: http://localhost:8075, catalog /catalog)"
    ;;
tile-router)
    echo "lane-stack: tile-router ready at http://localhost:8075 (martin + mapproxy behind it)"
    ;;
mapproxy)
    echo "lane-stack: mapproxy ready at http://localhost:8091"
    ;;
imagor)
    echo "lane-stack: imagor ready at http://127.0.0.1:8079"
    ;;
esac
