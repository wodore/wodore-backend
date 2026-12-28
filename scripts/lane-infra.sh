#!/usr/bin/env bash
# Shared Infisical-or-not resolution for the lane scripts. SOURCE it, never
# run it:
#
#   source "$(dirname "${BASH_SOURCE[0]}")/lane-infra.sh"
#   lane_infra_resolve [--silent]       # once per script
#   "${LANE_INFRA_PREFIX[@]}" cmd …     # cmd under the resolved wrapper
#
# Every lane script used to run its command through
#   infisical run --env=dev --path /backend -- cmd
# so the postgres credentials never touched the host environment. Hosts
# WITHOUT Infisical (dev-vm: CLI installed, linked to no project, not
# logged in) take the DIRECT path instead — the command runs bare and
#
# - the backend reads config/.env itself (python-decouple: os.environ
#   first, then config/.env) — the Infisical dev secrets as plain vars;
# - this helper exports POSTGRES_USER / POSTGRES_PASSWORD for the
#   `docker exec … psql` helpers: environment → config/.env → the
#   docker-compose.yml defaults (wodore/wodore).
#
# Mode selection (WODORE_LANE_INFRA, default auto):
#   auto       probe `infisical run … -- true` — bounded to 10 s, stdin
#              closed so a login prompt cannot hang; success → infisical,
#              anything else → direct
#   infisical  force the wrapper, no fallback (fails like before)
#   direct     skip the probe
# Nothing is cached — a login/logout takes effect with the next call. The
# probe costs ~50 ms where Infisical is not linked.
#
# --silent keeps today's `infisical run --silent` for batch scripts;
# scripts that may run interactive commands (lane-run.sh) omit it.
# See AGENTS.md § Worktrees / workz → No-Infisical mode.

LANE_INFRA_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
#: docker-compose.yml db/martin defaults — the dev-stack credentials.
LANE_INFRA_PG_USER_DEFAULT="wodore"
LANE_INFRA_PG_PASSWORD_DEFAULT="wodore"

# Value of KEY in the repo's config/.env (`KEY=value`, optional surrounding
# quotes — python-decouple's RepositoryEnv shape); empty when absent.
_lane_infra_dotenv() {
    local file="$LANE_INFRA_ROOT/config/.env" value
    [ -f "$file" ] || return 0
    value="$(sed -n "s/^$1=//p" "$file" | head -1)"
    value="${value#\"}"
    value="${value%\"}"
    value="${value#\'}"
    value="${value%\'}"
    printf '%s' "$value"
}

# python-decouple's lookup order: os.environ first, then config/.env, then
# the compose default.
lane_infra_pg_value() { # KEY DEFAULT → stdout
    local value="${!1:-}"
    [ -n "$value" ] || value="$(_lane_infra_dotenv "$1")"
    printf '%s' "${value:-$2}"
}

# Resolve the wrapper once: LANE_INFRA_MODE (infisical|direct) and
# LANE_INFRA_PREFIX (the array to splice in front of a command). In direct
# mode POSTGRES_USER/POSTGRES_PASSWORD are exported for docker-exec helpers.
lane_infra_resolve() {
    [ -n "${LANE_INFRA_MODE:-}" ] && return 0
    local mode="${WODORE_LANE_INFRA:-auto}" silent=""
    [ "${1:-}" != "--silent" ] || silent="--silent"
    case "$mode" in
    auto)
        if command -v infisical >/dev/null 2>&1 &&
            timeout 10 infisical run --env=dev --path /backend --silent --log-level warn -- true </dev/null >/dev/null 2>&1; then
            mode=infisical
        else
            mode=direct
        fi
        ;;
    infisical | direct) ;;
    *)
        echo "lane-infra: WODORE_LANE_INFRA must be auto, infisical or direct (got '$mode')" >&2
        return 2
        ;;
    esac
    LANE_INFRA_MODE="$mode"
    if [ "$mode" = "infisical" ]; then
        LANE_INFRA_PREFIX=(infisical run --env=dev --path /backend $silent --log-level warn --)
        return 0
    fi
    POSTGRES_USER="$(lane_infra_pg_value POSTGRES_USER "$LANE_INFRA_PG_USER_DEFAULT")"
    POSTGRES_PASSWORD="$(lane_infra_pg_value POSTGRES_PASSWORD "$LANE_INFRA_PG_PASSWORD_DEFAULT")"
    export POSTGRES_USER POSTGRES_PASSWORD
    LANE_INFRA_PREFIX=(env "POSTGRES_USER=$POSTGRES_USER" "POSTGRES_PASSWORD=$POSTGRES_PASSWORD")
    if [ "${WODORE_LANE_INFRA:-auto}" = "auto" ]; then
        echo "lane-infra: infisical unavailable — running directly on config/.env (DB credentials: ${POSTGRES_USER}@localhost)" >&2
    fi
    if [ ! -f "$LANE_INFRA_ROOT/config/.env" ]; then
        echo "lane-infra: no config/.env in this checkout — without Infisical the backend has no settings;" \
            "create it from config/.env.template (AGENTS.md § No-Infisical mode)" >&2
    fi
    return 0
}

# The shared dev stack (docker compose, the template refresh) is managed
# from the MAIN checkout only: compose bind mounts are relative to the
# project directory, so a worktree run would repoint the shared containers
# at the worktree's copies (an empty pgdata makes the dev database look
# wiped). $1 = the calling script's name, for the message.
lane_infra_require_main_checkout() {
    if [ "$(git rev-parse --git-common-dir 2>/dev/null || true)" != ".git" ]; then
        echo "$1: this is a worktree — the shared dev stack is managed from the MAIN checkout only:" >&2
        echo "  cd \"\$(dirname \"\$(git rev-parse --path-format=absolute --git-common-dir)\")\" && scripts/$1 …" >&2
        return 1
    fi
}
