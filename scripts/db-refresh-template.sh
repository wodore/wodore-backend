#!/usr/bin/env bash
# Refresh wodore_template — the quiescent snapshot of the dev `wodore`
# database that workz lane databases are cloned from (createdb -T).
#
# Run this whenever a lane needs CURRENT dev data (new migrations applied,
# freshly imported huts, ...). Dump/restore is connection-tolerant, so the
# dev database can stay in use (martin, imagor, app) while this runs.
#
# MAIN CHECKOUT ONLY (refused in a worktree): the prepare step migrates and
# seeds with THIS checkout's code and venv — a lane must never stamp the
# shared template with its branch's schema.
#
#   scripts/db-refresh-template.sh              # dump → restore → prepare
#   scripts/db-refresh-template.sh --no-prepare # dump/restore only
#
# The prepare step (default) brings the snapshot to the current main: every
# `django_cache_*` table is truncated (cold caches make a small template),
# django-q2's queue tables are emptied (`TRUNCATE django_q_task,
# django_q_ormq`), `migrate` and `map_seed` run against the TEMPLATE from
# this checkout's venv, then ANALYZE. Lanes therefore start on the current
# main migrations while the `wodore` database stays the untouched dev data
# — it is never migrated here. --no-prepare keeps the snapshot exactly as
# dumped (then migrate the lane copy: scripts/lane-run.sh .venv/bin/python
# manage.py migrate).
#
# The queue tables hold the dev database's pending tasks — signed with ITS
# DJANGO_SECRET_KEY — and its task history. A lane must not inherit either:
# under another key (dev-vm: config/.env against a snapshot of the host's
# database) the lane's qcluster logs a `Failed to push task to queue`
# traceback per pending row before dropping it. django_q_schedule is kept
# on purpose — unsigned, and it defines the recurring jobs.
#
# Takes a few minutes for the ~3.6 GB dev database.
#
# Targets are env-only (there is deliberately no positional argument —
# `db-refresh-template.sh wodore` must never mean "drop wodore"):
#   WORKZ_TEMPLATE_DB  drop/recreate target  (default: wodore_template)
#   WORKZ_SOURCE_DB    dump source           (default: wodore)
# The live dev DB and system DBs can never be the refresh TARGET.
set -euo pipefail

PREPARE=1
case "${1:-}" in
"") ;;
--no-prepare) PREPARE=0 ;;
*)
    echo "usage: $0 [--no-prepare]   (targets: WORKZ_TEMPLATE_DB / WORKZ_SOURCE_DB env)" >&2
    exit 2
    ;;
esac
if [ $# -gt 1 ]; then
    echo "usage: $0 [--no-prepare]   (targets: WORKZ_TEMPLATE_DB / WORKZ_SOURCE_DB env)" >&2
    exit 2
fi

TEMPLATE_DB="${WORKZ_TEMPLATE_DB:-wodore_template}"
SOURCE_DB="${WORKZ_SOURCE_DB:-wodore}"

if [ "$TEMPLATE_DB" = "$SOURCE_DB" ]; then
    echo "db-refresh-template: refusing: template and source are the same database ('$TEMPLATE_DB')" >&2
    exit 1
fi
for protected in wodore postgres template0 template1; do
    if [ "$TEMPLATE_DB" = "$protected" ]; then
        echo "db-refresh-template: refusing to drop/recreate '$TEMPLATE_DB' (protected: live/system database)" >&2
        exit 1
    fi
    if [ "$SOURCE_DB" = "$protected" ] && [ "$protected" != "wodore" ]; then
        echo "db-refresh-template: refusing '$SOURCE_DB' as source (system database)" >&2
        exit 1
    fi
done

# Everything below needs the postgres credentials in the environment, and
# the prepare step's manage.py calls need the same wrapper as lane-run.sh
# (infisical injects POSTGRES_DB=wodore; the inner `env POSTGRES_DB=…` wins).
# Rather than threading `bash -c` bodies through the wrapper, the script
# re-runs ITSELF under it once (scripts/lane-infra.sh: infisical where it is
# linked, direct on config/.env + the compose-default credentials elsewhere).
if [ "${DB_REFRESH_WRAPPED:-0}" != "1" ]; then
    source "$(dirname "${BASH_SOURCE[0]}")/lane-infra.sh"
    lane_infra_require_main_checkout db-refresh-template.sh
    lane_infra_resolve --silent
    exec "${LANE_INFRA_PREFIX[@]}" env DB_REFRESH_WRAPPED=1 \
        "$LANE_INFRA_ROOT/scripts/$(basename "${BASH_SOURCE[0]}")" "$@"
fi

if [ "$PREPARE" = 1 ] && [ ! -x .venv/bin/python ]; then
    echo "db-refresh-template: no .venv/bin/python in this checkout — the prepare step migrates with it (uv sync --extra private, or pass --no-prepare)" >&2
    exit 1
fi

# Resolve the postgres container by its exact name (see AGENTS.md). `|| true`
# keeps a missing container a *checkable* error instead of a silent set -e exit.
CID="$(docker ps --format '{{.ID}} {{.Names}}' | grep -w django-local-postgis | head -1 | cut -d' ' -f1 || true)"
if [ -z "$CID" ]; then
    echo "db-refresh-template: no postgres container running (django-local-postgis)" >&2
    exit 1
fi

docker_exec() { docker exec -i -e PGPASSWORD="$POSTGRES_PASSWORD" "$CID" "$@"; }
psql() { docker_exec psql -h localhost -U "$POSTGRES_USER" -v ON_ERROR_STOP=1 -q "$@"; }

echo "refreshing $TEMPLATE_DB from $SOURCE_DB (this takes a few minutes)..."
psql -d postgres \
    -c "DROP DATABASE IF EXISTS $TEMPLATE_DB" \
    -c "CREATE DATABASE $TEMPLATE_DB TEMPLATE template0 OWNER $POSTGRES_USER"
docker_exec pg_dump -h localhost -U "$POSTGRES_USER" "$SOURCE_DB" |
    docker_exec psql -h localhost -U "$POSTGRES_USER" -v ON_ERROR_STOP=1 -d "$TEMPLATE_DB" -q

if [ "$PREPARE" = 1 ]; then
    # 1) cold caches — every django_cache_* table (createcachetable names),
    #    whatever the snapshot's cache aliases were.
    tables="$(psql -d "$TEMPLATE_DB" -tAc "SELECT tablename FROM pg_tables
        WHERE schemaname = 'public' AND tablename LIKE 'django\\_cache\\_%' ORDER BY 1")"
    truncate=""
    for table in $tables; do truncate="${truncate:+$truncate, }\"$table\""; done
    if [ -n "$truncate" ]; then
        psql -d "$TEMPLATE_DB" -c "TRUNCATE $truncate"
        echo "truncated cache tables: $(echo "$tables" | tr '\n' ' ')"
    fi
    # 2) empty django-q2's queue and task history — signed with the dev
    #    database's DJANGO_SECRET_KEY, so a lane on another key drops each
    #    pending row with a traceback (see the header). django_q_schedule
    #    stays: the recurring jobs.
    psql -d "$TEMPLATE_DB" -c "TRUNCATE django_q_task, django_q_ormq"
    echo "emptied django-q2 queue tables: django_q_task, django_q_ormq (django_q_schedule kept)"
    # 3) current main migrations + seed, from THIS checkout (the inner
    #    POSTGRES_DB beats the infisical-injected dev DB name).
    echo "preparing $TEMPLATE_DB: migrate + map_seed (this checkout's venv)..."
    env POSTGRES_DB="$TEMPLATE_DB" .venv/bin/python manage.py migrate --noinput
    env POSTGRES_DB="$TEMPLATE_DB" .venv/bin/python manage.py map_seed
fi

psql -d "$TEMPLATE_DB" -tAc "ANALYZE"
echo "done: $TEMPLATE_DB is a fresh snapshot of $SOURCE_DB ($(psql -d "$TEMPLATE_DB" -tAc "SELECT pg_size_pretty(pg_database_size('$TEMPLATE_DB'))"))"

if [ "$PREPARE" = 1 ]; then
    echo "prepared: cache tables truncated, django-q2 queue emptied (django_q_task, django_q_ormq), migrations + map_seed at $(git rev-parse --short HEAD) — lanes clone it with scripts/lane-db.sh create"
else
    echo "not prepared (--no-prepare): migrate + seed your lane copy — scripts/lane-run.sh .venv/bin/python manage.py migrate"
fi
