#!/usr/bin/env bash
# Idempotent lane provisioning — the single setup entry shared by every host:
#
#   workz start  → .workz.toml [hooks] post_start
#   paseo        → paseo.json worktree.setup (after `workz sync --isolated`)
#   pi agent     → lane step 1 (the global pi hook runs `workz sync
#                  --isolated`, which fires NO hooks)
#
# workz sync has already copied .env*/.infisical.json and allocated the port
# range + DB name (managed block in .env.local). This script creates what
# sync cannot: the lane venv, the backend's config/.env + media (hosts
# without Infisical), the lane database and the martin_sync copy.
# All steps are idempotent — re-running after a crash is safe.
set -euo pipefail
cd "$(dirname "$0")/.."

scripts/lane-venv.sh

MAIN_CHECKOUT="$(dirname "$(git rev-parse --path-format=absolute --git-common-dir)")"

# config/.env — the backend's whole development configuration on hosts
# without Infisical (scripts/lane-infra.sh → direct mode). workz copies only
# root-level .env* files and the pi lane step's `workz sync --isolated`
# fires no hooks at all, so a fresh lane has none and cannot even run
# `manage.py check`. Seed it from the main checkout (gitignored on both
# sides); a lane's own config/.env is kept.
if [ ! -f config/.env ]; then
    if [ -f "$MAIN_CHECKOUT/config/.env" ]; then
        cp "$MAIN_CHECKOUT/config/.env" config/.env
        echo "lane-setup: config/.env copied from the main checkout"
    else
        echo "lane-setup: no config/.env here nor in the main checkout — without Infisical the backend has no settings;" \
            "create one from config/.env.template (AGENTS.md § No-Infisical mode)" >&2
    fi
fi

# media/ — gitignored uploads. A lane shares the main checkout's directory
# (imagor reads it from there) instead of starting with an empty one; an
# existing file/symlink is kept. Never committed (.gitignore has /media).
if [ ! -e media ] && [ ! -L media ] && [ -d "$MAIN_CHECKOUT/media" ]; then
    ln -s "$MAIN_CHECKOUT/media" media
    echo "lane-setup: media → $MAIN_CHECKOUT/media"
fi

scripts/lane-db.sh create
scripts/sync-martin.sh

echo "lane-setup: ready — dev server: scripts/lane-dev.sh fg|start (port $(sed -n 's/^PORT=//p' .env.local 2>/dev/null || true))"
