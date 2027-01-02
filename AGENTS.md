# wodore-backend Development Guide

Quick reference for agents and contributors working on wodore-backend.

**Note**: This file should be updated whenever important development
information, patterns, or infrastructure details are discovered during work
on the project.

## Essential Commands

Django commands run through the `app` wrapper (loads the environment via
Infisical):

```bash
source .venv/bin/activate    # activate virtualenv first

app makemigrations           # Django commands via app (uses Infisical env)
app migrate
app update_availability --all

inv tests                    # run the test suite — mandatory after any change
inv check.types              # pyrefly type check
inv lint                     # ruff lint + format check
```

- `app` expands to `infisical run --env=dev --path /backend -- app <command>`
  (no `--silent`: it swallows the child's stdout — interactive commands like
  `app createsuperuser` would hang with invisible prompts).
- Without Infisical, plain `.env` files work too:
  `uv run python manage.py <command>` — see § Worktrees / workz →
  No-Infisical mode for the `config/.env` keys a dev-vm lane needs.

## Environments & URLs

| Environment | API / OpenAPI                           | Frontend                 |
| ----------- | --------------------------------------- | ------------------------ |
| Local       | <http://localhost:8000/v1/openapi.json> | <http://localhost:9000>  |
| Staging     | <https://hub.stg.wodore.com>            | <https://stg.wodore.com> |
| Production  | <https://hub.wodore.com>                | <https://wodore.com>     |

- Deployed OpenAPI may lag during active development.
- API CDN hosts: `hub.cdn.wodore.com` / `hub.cdn.stg.wodore.com` (BunnyCDN);
  vector tiles: `tiles.wodore.com` / `tiles.stg.wodore.com`.
- Deployment lives in the burginfra repo (see Related Projects): new docker
  builds auto-update staging, production is a manual merge to `main`.

## Changelog & Pull Requests

Both changelogs are auto-generated on release — never edit them by hand and
never ship changelog entries inside PRs. Full conventions:
[CONTRIBUTING.md](CONTRIBUTING.md).

- PR titles are changelog-ready: imperative, capitalized, no
  conventional-commit tags (they land in `CHANGELOG.md` verbatim).
- Label every PR with a `type:*` label; API changes additionally get an
  `api:*` label and also appear in `CHANGELOG_API.md` (see API Versioning).
- CI quirk: workflow events sometimes don't fire for a branch — proactively
  merge `origin/main` before pushing, or recreate the PR from a fresh
  branch name. Prefer fresh branch names per PR.

- `CHANGELOG.md`: built by `inv release` from merged PR titles.
- `CHANGELOG_API.md`: regenerated from PRs labeled `api:*`.

## Authentication Modes

Two feature flags (see `server/settings/components/oidc.py`):

| Mode                           | Flags                     | Admin login                                  | Frontend/API auth                    |
| ------------------------------ | ------------------------- | -------------------------------------------- | ------------------------------------ |
| Zitadel (prod/staging default) | `OIDC_ENABLED=true`       | OIDC SSO                                     | Zitadel tokens (introspection)       |
| Local (dev/test default)       | `LOCAL_AUTH_ENABLED=true` | classic Django login (`app createsuperuser`) | built-in provider at `/oauth/local/` |

- `LOCAL_AUTH_ENABLED=true` is hard-refused outside `DJANGO_ENV=development|test`.
- OIDC enabled + provider unreachable = startup fails fast (`ImproperlyConfigured`).
- Frontend local mode: `WODORE_OICD_ISSUER_URL=http://localhost:8000/oauth/local`,
  `WODORE_OICD_CLIENT_ID=wodore-local-dev`, any `WODORE_OICD_RESOURCE_ID`.
- Local users: `app local_auth_users` (<admin@local.test> / admin-dev,
  <editor@local.test> / editor-dev).
- Test tokens: `POST /oauth/local/token` with `grant_type=password`,
  `client_id=wodore-local-dev-password`, `client_secret=wodore-local-dev-secret`
  (dev/test-only client seeded by `app local_auth_users`).

## Project Structure & Tech Stack

- **Framework**: Django with django-modern-rest (dmr, not DRF) for the API
- **Admin**: Django Unfold — [Documentation](https://unfoldadmin.com/docs/)
- **Database**: PostgreSQL with PostGIS
- **Django Apps**: `server/apps/` (e.g., `huts/`, `availability/`, `organizations/`)
- **Settings**: `server/settings/components/` (modular settings files)
- **API**: controllers in `api.py` modules, each exporting a `paths` list
- **Secrets**: Infisical or `.env` files for environment variables
- **Dependencies**: `hut-services` library for external hut information and
  booking data

## Documentation

### Work In Progress

Local working notes go under `_work/` (git-ignored), named
`yymmdd_working_title.md`. Keep the document up to date while working.

### Translations (gettext)

`LOCALE_PATHS = ("locale/",)` holds the gettext catalogs; `LANGUAGE_CODE`
is `de`, `settings.LANGUAGES` (de/en/fr/it) is the canonical language
list. `.mo` files are gitignored: run `app compilemessages` (needs
`gettext`) after pulling/changing `.po` files — CI and the docker image
build compile them automatically. Regenerate msgids with
`app makemessages -l <lang>`; the per-language `/llms.<lang>.txt`
variants render through these catalogs (`{% translate %}` in
`server/templates/txt/llms.txt`, locale active per URL — see
`server/apps/main/views.py`).

### WEPs (Wodore Enhancement Proposals)

Technical proposals for significant features and architectural decisions:

- **Location**: `docs/weps/board/` — blog posts in MkDocs
- **Format**: single-sentence summary + detailed analysis with categories/tags
- **Build**: `inv docs.serve` — shows all WEPs with integrated TOC
- **Online**: `/weps/` (index), `/weps/tags/`, `/weps/category/`

## Related Projects

The Wodore ecosystem:

- **Backend** (this repository): `$REPO_WODORE_BACKEND`
- **Frontend**: `$REPO_WODORE_FRONTEND` — Quasar/Vue.js application
- **Hut Services (public)**: `$REPO_WODORE_HUT_SERVICE` — schemas and base
  services for external hut information
- **Hut Services (private)**: `$REPO_WODORE_HUT_SERVICE_PRIVATE` — external
  booking service implementations (HRS, SAC, …)
- **BurgInfra (deployment)**: `$REPO_BURGINFRA` — production and staging
  deployment; new docker builds auto-update staging, production needs a
  manual merge to `main`

### Local Editable Hut-Services

For local development, `hut-services` and `hut-services-private` can be
installed as editable sources from the sibling checkouts (see
`[tool.uv.sources]` in `pyproject.toml`). Switch **both** to path sources
together (uv resolves the private package's `../hut-services` path
dependency and conflicts with a git pin), then run `uv sync --extra
private` — the `private` extra is required to install `hut-services-private`
at all (plain `uv sync` omits it).

## Infrastructure

### Docker Compose Services (dev only)

Defined in `docker-compose.yml` — development only, never used in production.
Start/stop single services from the **main checkout** with
`scripts/lane-stack.sh <service> up|stop` (= the `paseo.json` scripts
`db:*`, `martin:*`, `tile-router:*`, `mapproxy:*`, `imagor:*`):

- **PostgreSQL (PostGIS)** — port 5432, image `postgis/postgis:16-3.5-alpine`
- **Imagor** (image processing) — port 8079
- **Martin** (vector tile server, pinned `ghcr.io/maplibre/martin:2.1.0`) +
  **tile-router** (nginx) — port 8075
- **MapProxy raster facades** — port 8091

`db` and `martin` are pinned as a pair: martin ≥ 2.x checks
`PostGIS_Lib_Version()` and refuses PostGIS < 3.5 (`16-3.4` image →
"PostGIS version 3.4.3 is too old", crash-loop). Same PostgreSQL major, so
the existing pgdata keeps working — `lane-stack.sh db up` recreates the
container on the new image; the databases' `postgis` extension stays 3.4
until an optional `ALTER EXTENSION postgis UPDATE`. In compose,
`tile-router` depends on martin AND mapproxy, `mapproxy` on db (`up`
starts the dependencies; `--wait` fails on a crash-looping container).

### Dependabot

`.github/dependabot.yml` — weekly version updates (Friday 17:00 UTC) for `uv`
(`pyproject.toml`/`uv.lock`) and `npm` (Tailwind, yarn 1), one pull request
per dependency, labeled `type:deps`; uv pull requests also carry `BUILD`
because they touch `uv.lock`. Majors are ignored on purpose — bump the
`==X.*` pins in `pyproject.toml` yourself. The exact `pyrefly` pin (bump it
deliberately, diagnostics move between minors) is listed under `ignore`
there, keep both in sync. Linting is ruff only (pre-commit): the flake8 /
wemake toolchain of the original template was removed as unused; `inv deps`
(deptry) reports unused or undeclared imports.

- **Private Git source**: `uv.lock` pins `wodore/hut-services-private`, which
  Dependabot can only read through the `HUT_SERVICES_PRIVATE_TOKEN`
  **Dependabot secret** (Settings → Secrets and variables → Dependabot; a
  fine-grained token with Contents: Read on that repository — Actions secrets
  are a separate store). The `registries` block and the uv entry's
  `registries: [github]` depend on it. If the secret ever disappears, comment
  both out again: a reference to a missing secret makes Dependabot abort
  *every* uv job with `422 Secret Not Found` — including the dependency-graph
  refresh that closes fixed alerts — whereas without the reference only
  version updates fail (`git_dependencies_not_reachable`).
- **No `allow: dependency-type: production`** on uv (unlike the frontend):
  Dependabot classifies every transitive uv package as development, so that
  filter would also silence security updates for vulnerable transitive
  packages.
- **Run history**: Actions → "Dependabot Updates"
  (`gh run list --workflow "Dependabot Updates"`); the logs name the failing
  dependency and error.

### Tiles (Martin + tile-router + MapProxy)

- **Martin** serves vector tiles from PostGIS; configuration
  `martin_sync/config/martin.yaml` is generated by `app martin_sync`
  (Martin loads its config at startup — restart to pick up changes).
  Endpoints: `http://localhost:8075/huts/{z}/{x}/{y}.pbf`,
  catalog at `/catalog`. DB sources: `huts` (public+active huts),
  `geoplaces_view`, `geoplaces`, `availability` (params `date`/`days`/
  `days_max_zoom`/`cache_ttl`, see `server/apps/availability/tiles.py`).
- **Tile-router** (`tile_server/tile-router.conf.template`, nginx) is the
  single tile origin: `/raster/*` → MapProxy facades, `*.mlt` → Martin with
  MLT accept header, everything else → Martin. `MARTIN_TILE_URL` (default
  `http://localhost:8075`) points here. 7d immutable browser caching; the
  styles' `?v=N` param busts. It also derives Bunny CDN purge tags from the
  URL automatically — new sources/facades are purgeable with no nginx edit
  (see the template comments).
- **MLT (MapLibre Tile) v1**: any source is also served as MLT on the
  explicit `.mlt` URL space (serve-time conversion, implicit on
  Martin ≥ 1.16). Only the literal `.mlt` suffix selects MLT — extension-less
  /`.pbf`/`.mvt` stay MVT. Opt-in is style-side (`encoding: mlt` + `.mlt`
  tiles template). Source ids must be underscore-only (hyphens break MLT
  serving and purge tagging).
- **MapProxy facades** (`tile_server/mapproxy/`): `world_topo`
  (OpenTopoMap + basemap.at + swisstopo) and `world_satellite` (ESRI), both
  served as WebP. Styles reference them via implementation-agnostic
  `/raster/tiles/...` paths. See `tile_server/mapproxy/README.md` for the
  WebP recipe and the single-source passthrough gotcha.
- **Terrain postprocessing** (Martin ≥ 1.16): `contours` (server-traced MVT
  contour lines from Mapterhorn) and `hillshade` (baked raster PNG from AWS
  Terrain Tiles). Martin caches only upstream elevation tiles, not the
  postprocessed output. Test style: `wd-terrain-test`
  (`tile_server/styles/wd-terrain-test.json`).
- **Transitland passthrough** (`transitland_stops`): Martin proxies the
  Transitland v2 stops tileset with a server-side `apikey` header baked in
  by `martin_sync` (`TRANSITLAND_API_KEY`, a Django setting, through the env
  registry) — the key never appears in a client-visible URL.

## Common Patterns

### Models

- Use `TimeStampedModel` from `model_utils` for created/modified fields
- Custom managers in separate `managers.py` files
- Translation support with `gettext_lazy`

### Admin

- Inherit from `server.apps.manager.admin.ModelAdmin` (not Django's)
- Use `@display` decorator from `unfold.decorators` for custom displays
- Add apps to TABS in `server/settings/components/unfold.py` for tabbed navigation

### Managers

- Inherit from `server.core.managers.BaseManager`
- Define custom querysets for complex queries

### API Endpoints (dmr Controllers)

- One `Controller[...]` class per path (subclass
  `server.apps.api.controller.ApiController`); method per HTTP verb
  (`def get(...)`, `def post(...)`); docstring = description, endpoint
  slug = title
- Typed components: `parsed_query: Query[YourQueryModel]`,
  `parsed_body: Body[X]`, `parsed_path: Path[X]` (parameter names MUST be
  `parsed_*` — dmr silently skips others)
- Query/path models are plain pydantic models composed from
  `LanguageQuery` / `FieldsQuery` (`server.apps.translations.schema`,
  `server.apps.api.query`); descriptions via `Field(..., description=...)`,
  examples via `json_schema_extra={'example': ...}`
- **Every route sets `name=` on `dmr.routing.path` equal to
  `@modify(operation_id=...)`** (versioning keys on it; startup checks
  E003/E004 enforce the invariant)
- Response headers (Cache-Control etc.) via `@modify(headers=cache_headers(max_age=...))`
- Errors: `raise_not_found(...)`, `APIError({'code', 'detail'}, status_code=...)`
  — one error contract everywhere
- Serialization: `WodoreSerializer` dumps with `exclude_unset` — construct
  minimal DTOs/dicts, unset optional fields are absent from the JSON (not
  null). Keep that when adding fields
- Endpoints returning `HttpResponse` (ETag/304 paths) use
  `@validate(ResponseSpec(...))` + `self.to_response(...)`

## API Versioning

The API (`/v1/`) uses date-based contract versioning (`Api-Version` header /
`api_version` query param). Registry:
`server/apps/apiversions/registry.py`. Full runbook:
[docs/api-versioning.md](docs/api-versioning.md) and
[CONTRIBUTING.md](CONTRIBUTING.md). The rules that matter for any code change:

- **Versions are created only for breaking changes** (remove/rename, new
  required param, tightened validation, changed observable defaults, new
  response enum value). Additive changes need no version. Litmus test:
  would a client pinned to the current version behave differently after
  the deploy?
- **Breaking change PR** = new `VersionChange` (downgrade transforms keyed
  by `operation_id` — explicit ids required, system check enforces) +
  snapshot via `app api_snapshot` **committed in the PR** (CI checks
  presence) + contract tests + labels `type:*` and `api:breaking`.
- **At most one unreleased version**: if the current version has no
  `api/<date>` tag yet, amend its `VersionChange` (merge transforms, keep
  date, regenerate snapshot) — never stack a new version. CI gates this
  (`python3 -m server.apps.apiversions.registry_check`).
- **Release**: CI cuts the `api/<date>` tag when the docker build shipping
  it succeeds; `inv release` regenerates both changelogs.
- Response downgrades for pinned-old versions are applied by
  `ApiVersionMiddleware` uniformly to every JSON response (dmr controllers
  and GeoJSON endpoints alike); contract tests pin this. ETags on hut
  endpoints key on the resolved version + registry hash.

## Type Checking

Type checking is **pyrefly** — one engine for CLI, CI and editor LSP,
running `preset = "strict"` project-wide. django-stubs provides the Django
type vocabulary.

```bash
inv check.types        # or: uv run pyrefly check
```

**Rules & quirks** (hard-won, follow them):

- All new/changed code must be fully annotated — the implicit-any rules are
  on everywhere. Fix findings in code; there is **no baseline** and
  creating one is not an option.
- Suppressions are a last resort: bare `# type: ignore  # <short reason>`.
  Never `# pyright:` comments. For multi-line expressions pyrefly cannot
  suppress line-based — restructure to a single-line anchor (typed local,
  constant) and suppress that line.
- Established idioms: modeltrans `<field>_i18n: str` annotations ·
  `Manager.from_queryset(QuerySet)` factory (+ its one documented chain
  gap) · split-settings cross-file `# type: ignore` · `@override` from
  `typing` · django-stubs signatures for management commands
  (`add_arguments(parser: CommandParser)`, `handle(*args: Any, **options: Any)`)
  and admin hooks.
- Don't gate on ty (Astral): it has no Django support (many false
  positives here); revisit when astral-sh/ty#1018 lands.

## Testing

After making changes, **always run the test suite** to verify nothing is
broken — mandatory before considering work complete:

```bash
inv tests
```

**In a worktree**: use the lane runner instead (see § Worktrees / workz):

```bash
scripts/lane-run.sh .venv/bin/pytest
```

## Worktrees / workz

Agent worktrees are provisioned by [workz](https://github.com/rohansx/workz)
(see `.workz.toml`). Every worktree ("lane") gets:

- **Its own `.venv`** (never symlinked; synced with `--extra private` —
  plain `uv sync` silently omits hut-services-private)
- **Its own database** on the shared dev postgres, cloned from the
  quiescent `wodore_template` snapshot
- **A dev-server port** (range from 3400 up) and a **`martin_sync/` copy**
- **`config/.env` + `media/`** from the main checkout (copy + symlink —
  what hosts without Infisical need, see No-Infisical mode below)

**Lane setup** (idempotent — lane venv, `config/.env`/`media`, lane DB,
martin_sync copy):

```bash
scripts/lane-setup.sh
```

**Run commands against the lane DB** with the standard wrapper, never raw
`infisical run` (the lane DB name in `.env.local` must win over the
infisical-injected one; without Infisical the wrapper runs the command
directly — No-Infisical mode):

```bash
scripts/lane-run.sh .venv/bin/pytest
```

**Dev server**: `scripts/lane-dev.sh fg|start|stop|status|attach|kill` —
runserver plus a django-q2 qcluster, guarded so the qcluster is torn down
when runserver stops. `QCLUSTER=0` disables the qcluster.
**Teardown**: `scripts/lane-teardown.sh` (dev server → martin → lane DB,
idempotent).

After `source .venv/bin/activate` in the lane, `app <command>` runs against
the **lane** database (the main checkout's `app` targets dev).

**Rules:**

- **Never run `docker compose` against the shared dev stack from a
  worktree** — the compose bind-mounts are relative, so a worktree run
  repoints the shared containers at the worktree's copies (an empty pgdata
  makes the dev database appear "wiped"). Use the lane scripts; run
  `docker compose` only in the main checkout (`scripts/lane-stack.sh`
  refuses elsewhere).
- Tile work _can_ happen in a worktree: `scripts/lane-martin.sh start`
  runs a lane-scoped martin + tile-router serving the lane DB on the lane
  port (`lane-run.sh` points `MARTIN_TILE_URL` there automatically).
  Work on the **shared** martin instance (image updates, shared config)
  stays in the **main checkout**.
- Work touching **imagor** is done in the main checkout — the shared
  container reads the main checkout's media setup.

### No-Infisical mode

Infisical is optional for everything above. `scripts/lane-infra.sh` (used
by `lane-run.sh`, `lane-db.sh`, `lane-martin.sh`, `db-refresh-template.sh`)
resolves once per call: `infisical run … -- true` succeeds → the wrapper as
before; anything else (dev-vm: CLI installed, no project link, not logged
in) → the command runs **directly** and `config/.env` supplies the
environment (python-decouple: `os.environ` first, then `config/.env`).
`POSTGRES_USER`/`POSTGRES_PASSWORD` for the `docker exec … psql` helpers
then come from the environment, `config/.env`, else the docker-compose
defaults (`wodore`/`wodore`). Force a side with
`WODORE_LANE_INFRA=infisical|direct`; `WODORE_APP_NO_INFISICAL=1` skips
`lane-run.sh` in `app()` entirely.

- **`config/.env`** (gitignored; workz copies only root `.env*`, so
  `lane-setup.sh` copies the main checkout's into a lane that has none).
  From scratch: `cp config/.env.template config/.env` with
  `DJANGO_ENV=development`, `DJANGO_SECRET_KEY`,
  `DJANGO_TRUSTED_DOMAINS=localhost,dev-vm` (tailscale: the lane answers
  as `http://dev-vm:<port>` — needs a `0.0.0.0` runserver bind),
  `FRONTEND_DOMAIN`, `BACKEND_DOMAIN`, `DJANGO_ADMIN_URL`,
  `POSTGRES_DB/USER/PASSWORD=wodore`, `DJANGO_DATABASE_HOST=localhost`,
  `DJANGO_DATABASE_PORT=5432`, `IMAGOR_URL=http://127.0.0.1:8079`,
  `IMAGOR_KEY=my_key`, `MARTIN_TILE_URL=http://localhost:8075`. CI runs
  the suite on the same core vars (`.env.test`). The one optional secret is
  the Transitland key (`TRANSITLAND_API_KEY`, a Django setting:
  `martin_sync` resolves it through the env registry into the `apikey`
  header of the `transitland_stops` passthrough in the generated
  `martin_sync/config/martin.yaml`; without it those tiles answer 503 —
  Transitland's 401 for the missing `apikey`, surfaced by Martin). It is
  read like every other variable — `config/.env` on dev-vm; the registry
  takes the Django setting (decouple's boot-time snapshot of the process
  environment plus `.env`) before `os.environ`, so a shell export still
  works because decouple sees it. After changing it: `app martin_sync` in
  the main checkout (regenerates the shared `martin_sync/config/martin.yaml`),
  then restart Martin — it reads the bind-mounted config at START only, and
  `docker compose up` does not restart a container whose service definition
  did not change:
  `scripts/lane-stack.sh martin stop && scripts/lane-stack.sh martin up`.
  A lane's own martin mounts the lane's `martin_sync/` copy:
  `scripts/lane-run.sh .venv/bin/python manage.py martin_sync` there, then
  `scripts/lane-martin.sh stop && scripts/lane-martin.sh start`.
- **`media/`** (gitignored): `lane-setup.sh` symlinks the main checkout's —
  uploads land where the shared imagor reads them.
- **Template workflow**: lanes clone `wodore_template`
  (`lane-db.sh create`). Refresh it in the **main checkout**:
  `scripts/db-refresh-template.sh` dumps/restores `wodore`, then (default;
  `--no-prepare` skips) truncates every `django_cache_*` table, empties the
  django-q2 queue (`TRUNCATE django_q_task, django_q_ormq`), runs
  `migrate` + `map_seed` with the main checkout's venv and `ANALYZE`s — so
  lanes start on the current main migrations while `wodore` stays the
  untouched dev data. The queue tables go because the snapshot's pending
  tasks are signed with the dev database's `DJANGO_SECRET_KEY`: on dev-vm
  `wodore` is a snapshot of the host's database and lanes run on another
  key (`config/.env`), so a lane's qcluster rejects every inherited queue
  row with one `Failed to push task to queue` traceback
  (`SignedPackage.loads` → `BadSignature`) and drops it — harmless and
  over after the lane's first start, and the only symptom of a template
  prepared before this step. `django_q_schedule` is unsigned and stays: it
  defines the recurring jobs. **Never `migrate` against `wodore` from a
  lane**; migrate the lane copy: `scripts/lane-run.sh .venv/bin/python
  manage.py migrate`.
- **Fresh DB** (no template): `migrate` runs on an empty database (the
  `basemaps` database check skips itself until its table exists); run
  `sqlsequencereset organizations` after loading the organizations fixture.
  The POI category tree only comes from `geoplaces_import_osm` or a dump.
- **Shared stack** (`paseo.json`): `db:start`/`db:stop`,
  `martin:start`/`martin:stop`, `imagor:start`/`imagor:stop` (+
  `tile-router:*`, `mapproxy:*`) → `scripts/lane-stack.sh <service>
  up|stop` — docker compose in the main checkout only (refused in lanes).
  The lane martin stays `lane-martin:start`/`lane-martin:stop` and comes up
  only against the `postgis/postgis:16-3.5` db image (same pin as compose,
  § Infrastructure).

### Reviews (Mangrove integration)

Open decentralized hut reviews via [Open Reviews (ORA)](https://docs.mangrove.reviews)
(openspec: `reviews-mangrove`; app `server.apps/reviews`). Every hut's
subject is `geo:{lat:.6f},{lon:.6f}?q={review-name}&u=30` — the
review name (OSM name → hut name fallback, PINNED on the hut's first
review). All upstream traffic goes through `MangroveClient`
(`client.py` — the ONLY module talking to `api.mangrove.reviews`,
API 0.4.1, contract-pinned via `fixtures/mangrove/`). Anonymous reads
are proxied/cached/filterred (blacklist + geo-match); writes require
auth, are signed with per-account **server-held ES256 keypairs**
(`ReviewerKey`, Fernet-encrypted under `ORA_KEY_ENCRYPTION_KEY`,
PROTECT FKs) and logged append-only (`SubmittedReview`, state
pending→accepted/failed).

- **Settings** (`components/reviews.py`): `ORA_*` env vars.
  `ORA_ENABLED` defaults **on in dev/test, off in production**.
  `ORA_WRITES_ENABLED` (default off everywhere) gates all write paths —
  no Open Reviews sandbox exists; test reviews publish permanently.
  `ORA_IDENTITY_ENABLED` (default off) gates the JWK export/import
  endpoints until re-auth is implemented. Enabled-but-keyless in
  production fails startup (`ImproperlyConfigured`).
- **Key-secret rotation**: add-new-keep-old — set
  `ORA_KEY_ENCRYPTION_KEY` to the new secret and move the old one
  into `ORA_KEY_ENCRYPTION_KEYS_OLD` (comma-separated); keys derive
  via SHA-256 → Fernet/MultiFernet. Losing all secrets = users lose
  edit/delete of past reviews (upstream dataset unaffected).
- **Erasure**: `app reviews_erase_user <email>` (`--export` first) —
  signs+relays delete actions (idempotent), then destroys
  key/profile/log rows. The only sanctioned way to delete a user with
  reviews (PROTECT FKs block naive `user.delete()`).
- **Quota/moderation**: per-user 24 h quotas counted from the log
  (submit / edit+delete classes); `ReviewBlacklist` hides signatures
  from serving only (never mutates the open dataset); abuse reports
  relay as signed `report_abuse` actions.
- **Fixtures**: recorded against **reserved test subjects only**
  (`geo:0,0?q=Test&u=100` family); never re-record against real hut
  subjects. Upstream isn't frozen — re-verify on 0.4.x drift.
- **Frontend**: out of scope; informative tasks live in the openspec
  change (§11).

### Error Tracking (Sentry protocol)

`sentry-sdk` initialized in `server/settings/components/sentry.py`,
included FIRST in the settings list (before logging config). Rules:

- **DSN-gated**: no `SENTRY_DSN` env var → SDK never initializes
  (dev/test/CI are always telemetry-free). Staging/prod get the DSN from
  Infisical.
- **Vendor-neutral**: the DSN decides the destination — sentry.io or Better
  Stack (Sentry-SDK-compatible ingestion). Switching vendors = swap DSN,
  never a code change. Rollback = unset the DSN.
- **Release = `GIT_HASH`** (per-commit deploys) in both staging and prod;
  package semver rides along as an `app_version` event tag.
- **`SENTRY_TRACES_SAMPLE_RATE`** (default 0.05, `0` = errors-only) —
  health checks are never traced (sampler excludes `/health/`).
- **PII stays off**: `send_default_pii=False` is fixed — do not flip
  without a privacy review. Caveat: this only covers SDK-attached data —
  PII that app code writes _into log messages_ still flows into
  breadcrumbs and error events; keep tokens/emails out of log calls.
- **django-q2 failures** reach Sentry via the in-repo error reporter
  (`server/core/q2_sentry.py`, wired through `Q_CLUSTER["error_reporter"]`)
  — q2 itself swallows task exceptions.

### Map Layers (basemaps app)

Overlays and basemaps live in `server/apps/basemaps`: `MapLayer` rows
(role basemap|overlay; `(slug, spec, profile)` variants — `full` complete
MapLibre styles vs `subset`, the strict Leaflet-renderable whitelist in
`server/apps/basemaps/validation.py`; `version` records the rules a row
was validated against), parameters (scalar + `opacity-curve` widgets,
`{{token}}` nodes in styles), category links, coverage.

Serving: `GET /v1/map/catalog` (dmr) and `GET /v1/map/styles/{slug}.json`
(plain view; `?mode=tokenized`, `?spec=`, `?profile=full|subset` — omitted
stays profile-agnostic; subset clients never receive full variants).

**Names are localized** (the catalog `name` is what the frontend renders
for chips, cluster popups and legend headers; it passes `?lang=`): the
base column is the German master data (`LANGUAGE_CODE`) and `i18n`
carries `name_en`/`name_fr`/`name_it` — served as `name_i18n or name`
under `override(lang)`; a row without a translation falls back through
`MODELTRANS_FALLBACK` to the base name. The seed owns them
(`AMENITY_NAMES` for the ten POI overlays, inline `i18n` on the other
overlay/basemap entries; `map_seed` rewrites them like the name, and a
`name_de` key is never read — the German goes in the base column; NULL
and `{}` are the same "no translations" to the seed). The served text
is a CONTENT input of `catalog_version()` and `_layer_version`
(`_layer_text_digest` / `_text_input`), and `lang` is in every ETag.
Descriptions, legend titles, filter labels and parameter labels are
still English everywhere. A name change ships with `app map_seed` on the
environment and rotates the touched rows' `?v=` once (the token folds
`modified`).

**Style validation flow** (full detail:
[docs/map-style-subset-spec.md](docs/map-style-subset-spec.md)):

- **Saves** gate in `MapLayer.clean()`: structural + parameter-token
  checks → subset walker (`profile=subset` rows) → styl as a subprocess
  when a binary is on PATH (absent = silent skip). E-codes block unless
  listed in the row's `styl_ignored_rules` (JSON codes, `["*"]` skips
  styl entirely — external-derived styles); W-codes never block.
- **Seed** (`map_seed`): the upsert calls the walker + styl directly
  (update_or_create bypasses clean()); external-derived rows carry
  `styl_ignored_rules: ["*"]`. New subset rows are tagged manually in
  `map_seed` — never auto-tagged.
- **CI**: `validate_map_styles` sweep in the tests job + the
  `map-style-spec` job: **styl** (E-code lint) AND the authoritative
  `@maplibre/maplibre-gl-style-spec` validator (`scripts/
validate_map_styles_spec.mjs` — the exact call the frontend gates
  served styles with) over `dump_map_styles` output (ALL profiles,
  parameter tokens resolved) + `fixtures/styles/`. styl v0.0.6 lacks
  expression rules MapLibre enforces (the 2026-11-06 invalid-zoom-
  expression incident shipped through styl-clean) — never rely on
  styl alone; the maplibre validator is the ground truth (pin its
  version WITH the frontend dependency).

Caching: layer entries carry `style_version` (appended to `style_url` as
`&v=`) — a matching `?v=` serves immutable (1 y); unversioned fetches allow
the CDN edge 60 s of staleness. Volatile-parameter clocks (runtime `date`)
rotate every derived cache key — see `server/apps/basemaps/api.py` module
docstring. `martin_sync` serves tiles/sprites/fonts only — styles are
served by the API from the registry.

**Slots and anchors — the overlay stacking**: an overlay renders in a
slot (`MapSlot`, rows seeded bottom → top by `map_seed.SLOTS`):
`background` (areas) < `routes` (lines: hiking, MTB, cycling, slopes, ski
tours, snowshoe) < `places` (points/symbols: huts, accommodations,
transport stops, the POI families) < `ways` (empty reserve). Every vector
basemap row carries ONE ANCHOR PER SLOT (`MapLayer.anchors`,
`{"<slot>": {"before": "<layer id>"}}`) naming the basemap layer its
slot's overlays render below; the frontend inserts an overlay before its
slot's anchor, so lines and icons never share an insertion point (owner
2026-12-10: huts drew under ski routes while both sat in an unanchored
`ways` and the toggle order decided).

- `places` anchors are the keeper-label band bottom
  (`seed_lib.KEEPER_LABEL_PREFIXES`) on the wodore basemaps — the FIRST
  keeper layer in style order (`place_peak_label_rank_3` on MTK,
  `peak-rank1` on the OFM fallback); the client's `resolveOverlayAnchor`
  never places an overlay above it. `routes` anchors sit above the road
  network (routes run ON roads) and under every label.
- **Overlay vs village labels (advisor 2026-12-27, refined rule):** an
  ACTIVE overlay icon may displace place labels of Maptoolkit DATA rank
  ≥ 15, street names, minor water and the passive presence; it yields to
  place rank ≤ 14, every peak and the route-rich rail/metro stations.
  The wodore MTK basemaps split `place_point_label_rank_3` (data ranks
  14–17) at 14/15 — `…_ge15` (+ `place_line_label_rank_3`) below the
  overlay slot, `…_le14` above it, a keeper by prefix (Kandersteg,
  Naters, Eyholz …); both halves keep the `place_point_label_rank_3`
  prefix so every band detection keeps working, and their `text-padding`
  steps 9 → 4 px from z12. Stack bottom → top: low presence · street +
  rank 4–5 labels · high presence · rank ≥ 15 labels · **overlay slot** ·
  keepers (peaks, rank ≤ 14) · route-rich stations (`top`); the plain
  rail halts (`below-overlays`) sit right UNDER the slot, between the
  ≥ 15 labels and the keepers. `seed_lib.VILLAGE_LABEL_PREFIXES`
  is the presence cap (`presence_cap_index`); the passive presence stays
  below the ≥ 15 labels exactly as before. The OFM fallback is not split
  (no rank cut in its `village` class): overlays stay below its village
  labels. Consequence to know: an icon under a KEEPER village label's
  box still loses (Eyholz z12.45: Aldi 13 px from the "Eyholz" dot —
  draws from z13).
- Overlay NAMES only from z14 (`_OVERLAY_NAME_FIELD`: an empty
  `text-field` places no box; `text-opacity: 0` still collides) — the
  ten POI overlays + accommodations; huts keep theirs. The overlays'
  CLUSTERS always draw and never claim space (owner 2026-12-28:
  `icon-allow-overlap` + `icon-ignore-placement` true, both profiles, no
  text — a cluster sits on its most important member, in the village
  centre under the village label, so collision-aware clusters were culled
  at exactly the zooms where clusters are all there is, Meiringen z11.7;
  this supersedes the 2026-12-27 "collide like every other family", and
  both flags together do not evict any label, unlike the old
  `icon-overlap: always` alone). Their sort key is the raw key the other
  way round (`_cluster_sort_key`): the cluster on the more important
  members draws on top of a low-zoom stack.
- **Label anchor policy (owner 2026-12-27), the same everywhere:** a
  MapLibre anchor names the side of the TEXT touching the icon (`left`
  puts the name RIGHT of the icon, `bottom` ABOVE it). Names go right
  first, then left, then DROP (`text-variable-anchor ["left", "right"]`,
  `text-optional`); `text-radial-offset` presence 0.8 em, rail/metro
  1.0, overlays z12 1.0 → z14 1.1 → z15+ 1.25; `text-padding` 2,
  `text-max-width` 8, `text-justify auto`, no `text-anchor`. Taste call
  flagged in the PR: below-the-icon is equally conventional (Mapy).
- **Transit bands (advisor 2026-12-27):** the rail/metro stations split
  by route richness — route-rich (`route_onestop_ids` > 45 chars) ride
  `top`, the plain halts `below-overlays` (reversible). z15 means REAL
  stations only (`route_onestop_ids` > 20 chars = two routes or more);
  single-route bus "stations" join the stops at z16.
- **Density (advisor 2026-12-27, Bern z15 target ≈ 35/viewport):**
  groceries/shopping/services/finance presence from z14 (60 / 50 / 0 at
  z14–16), tourism z12 (70 …), utilities/automotive z14; minor-health
  bar 65 at z15. Measured Bern z15 presence-only after: 47 (restaurants
  14, transit 12, outdoor 9 — not in the advisor's levers).
- Raster basemaps carry NO anchors (overlays stack on top in slot order).
  An anchor naming a layer the style lacks is dropped by the client —
  that slot lands on top.
- `map_seed` gates the anchors of inline basemap documents (a missing
  layer fails the seed); external `style_url` basemaps are verified by
  `tests/apps/basemaps/test_map_slots.py` against committed layer
  snapshots (`fixtures/style_layers/` — re-record when upstream renames
  layers, see its README). A hand-edited basemap missing anchor layers
  is reported, never refused.
- Slots and anchors are catalog DATA: a change ships with `app map_seed`
  on the environment (a manual deploy step — the deploy job only runs
  `migrate` + `martin_sync`) and needs no API version (the map payloads
  are schema-free).

**Selection plates and icon twins**: MapLibre has no per-feature
z-index, so the frontend raises a SELECTED place to the top of the
style as two layers — its selection plate (a `*-selected` circle,
opacity-gated on `feature-state selected`) and the plate's **icon
twin** (`<plate-id>-icon`: the icon layer's redraw with
`icon-allow-overlap`/`icon-ignore-placement`, filtered to nothing until
the click names the place). Every plate the seed defines has one
(huts, accommodations, the ten amenity overlays, both transport bands,
the five presence blocks), built by `seed_lib._selected_icon_twin`
from the icon layer it mirrors (same `icon-image`/`icon-size` — the #617
lesson — the icon's `icon-color` and halo ladder, a fixed white halo)
and sitting right after its plate. Plates and twins carry **no zoom
floor** (a place picked from the chooser below its band's floor or
importance gate must still show ring + icon), and every plate's filter
is its own icon layers' **without the zoom gate**
(`seed_lib.ungated_filter`: the kind/mode split stays, the gate and the
floors go; template-bound rows carry it as the `<band>_plate_filter` /
`raw_plate_filter` binding, seed-bound beside the filter — keep the two
in sync when editing one). A plate is opaque and raised ABOVE the icons:
one that also matched the OTHER band's places blanked a selected icon
there (advisor 2026-12-25 — the minor plates filtered on the count
alone; a family without a minor band binds its minor plate a
match-nothing filter). Each `wd:selected_twins` entry publishes that
ungated filter as `filter`: the frontend prepares a twin from the icon
layer's LIVE filter and stripped only `step` gates, so a transit twin
kept its `zoom >= n` floors (a selected tram station lost its icon
below z15 while its ring stayed) — take the published filter, or strip
every clause containing `["zoom"]`. The twin's own filter/opacity are
overwritten by the frontend (it gates opacity on `selected`).
**Hover** is a layer of its own — `*-hover` (`seed_lib._hover_plate`:
white disc + neutral `#2d3748` 1.5 px ring, `feature-state hovered` and
not `selected`, same radius/source as the plate, but the **`minzoom` and
`filter` of the icon layer it lifts** — an overlay's hover joins its two
icon layers, `any(clusters, raw from the raw floor through the gate)`).
It is a tap target (the frontend claims every `*-hover` beside its icon;
`queryRenderedFeatures` answers an opacity-0 circle at every zoom), so
it must exist exactly where its icon does (owner 2026-12-25: a tap on
empty map opened a z16 bus stop at z12.8). The overlays' catalog type
filter lists the hover id in `config.filters[].mapLayers` beside the icon
layers: the frontend replaces every listed layer's filter, so an
unlisted plate kept the authored one while its icons were type-filtered.
The plate is placed BELOW the icon layers and absent from the twin
manifest, because the frontend
raises every plate/twin to the top of the style, where a hover disc
would cover the icon. The halo is white in every state. A presence
block's hover plate rides its icons' `wd:placement` tier. Overlay
`wd:slot_layers` list it. Every document with twins lists them in
`metadata["wd:selected_twins"]` (`{plate, twin, icons, id, filter}` — the
frontend's lookup table instead of guessing by suffix; `filter` is the
ungated twin filter;
`compose_basemap_style` appends the presence blocks' entries to the
basemaps). The manifest is derived from the twin layers (each records
its icon layer and id property in a `//wd:selected-twin` editor comment
that never reaches a client) — `seed_lib.selected_twins_manifest`; the
filter reads the source's promoted id (`slug`, or `onestop_id` on the
Transitland sources) through `seed_lib.matches_nothing`. The Leaflet
subset has no plates and no twins.
`tests/apps/basemaps/test_selected_icon_twins.py` sweeps the whole CI
dump against the contract and pins the final twin list.

**Style templates — one shared style for many layers** (openspec
`map-style-templates`): a layer's style source is exactly one of inline
`style`, external `style_url`, or `MapStyleTemplate` (unique `(slug,
profile)`) plus the row's `style_bindings`. Templates carry
`{{layer.<key>}}` binding tokens (whole-node, inline and in object keys)
next to ordinary `{{param}}` and `{{env:…}}` tokens; bindings are
substituted **server-side** (`MapLayer.effective_style()`, memoized) —
every client keeps getting a complete document per layer under the same
URLs and `?v=` contract. Built-ins come from the row (`layer.slug`,
`layer.min_zoom`, `layer.max_zoom`); everything else is declared in the
template's `bindings_schema` (`type`, `default`, `min`/`max`,
`description`); a `null` binding removes the node; `layer.` is a
reserved prefix for parameter slugs. Bindings are admin-only (never in
the API) — parameters stay the user-facing knobs (`poi.icon_scale` on
the ten full POI rows; the current frontend shows one control per
overlay). The ten POI overlays bind `poi-overlay` (full + subset), the
tier-A presence rows bind `poi-presence`; code-side definitions live in
`seed_lib.STYLE_TEMPLATES` / `STYLE_TEMPLATE_SCHEMAS` / `POI_BINDINGS`.
`fixtures/style_parity/` pins the pre-conversion documents (the parity
test binds the templates and compares canonical JSON — full profile
modulo the icon-size multiplier);
`fixtures/styles/poi-overlay-gated-sample--medium--full.json` keeps the
importance-gate shape under both CI validators. The ten POI presence rows
bind `poi-presence`: tier A (health, outdoor, restaurant — hand-tuned
`POI_PRESENCE_SPECS`) and the seven low-tier families (groceries, shopping,
tourism, services, finance, utilities, automotive) BY RULE
(`seed_lib.low_tier_presence`, owner 2026-12-27: "most or even all should
have a presence layer"): the overlay's band one zoom later (groceries
13→60, 14→50, 15→45, 16→0; tourism 12→70 … 16→0; utilities/automotive
14→60, 15→50, 16→0 — all raw at `PRESENCE_ALL_RAW_CAP` = 16 at the latest),
never named, in the MINOR band under the street labels; the main band is
empty (`PresenceBand.match_nothing`, row `min_zoom` = `NEVER_ZOOM` 24) so
nothing of these families competes with transit, health or
accommodations. Never type a low-tier band — change the rule.

- Every read path uses the effective document: `api.py` (style endpoint,
  `?v=` tokens, ETags, presence composition), the `tile_assets` watcher
  and external verifier, `validate_map_styles`, `map_export_fixtures`,
  admin and preview. `dump_map_styles` takes no database — it binds the
  SEED's code-side templates with the seed's bindings, so CI validates
  what a fresh seed serves (a template customized in a database is
  validated at its save only). Tokens and cache keys fold the template's
  pk/`modified`/document digest, the post-default binding-values digest
  and `BINDING_REVISION`. Any binder error at serve time gates the layer
  out exactly like an unresolved env token (one warning per layer); a
  presence block that cannot bind is skipped and the basemap still serves.
- **Seed ownership by content fingerprint** (design D7): `map_seed`
  records a `seed_digest` on every template row and layer row it defines
  (a row's = inline `style` + `style_bindings` + the template it binds)
  and overwrites style content only while it still hashes to that digest
  — hand edits survive re-seeds and deploys; customized rows are reported
  and left alone; a detached row (inline, seed says bound) is never
  re-bound without `--force-styles`; a row whose seeded fields did not
  change is not written at all (no `modified` bump, no `?v=` rotation).
  Fingerprints and seed comparisons are NUMBER-NORMALIZED
  (`binding.normalized_json`: integral floats read as integers — the
  admin editor re-saves `5.0` as `5`, which is not an edit), and the
  template identity is part of a row's digest (a curator's re-binding is
  an edit; an untouched row follows a seed-side template change). Styles
  are validated two-phase — everything is checked before the first style
  write, and the whole write phase (templates, then rows) is one
  transaction. The run report names customized/detached rows, key gaps,
  and POI rows that differ from the parity fixture. Parameter links are
  added only for tokens the stored document (or the stored template of a
  bound row) references.
- **Admin / live editor**: the template editor previews the template
  bound for a chosen layer ("Preview as") with a variables panel
  (preview-only overrides) and lint findings by path; a bound layer row
  edits its bindings, shows the bound document read-only and offers
  **Detach from template** (bound document → the row's own inline style,
  editable as before). There is no reverse mapping from a rendered
  document back to template + bindings: a per-group change is a binding
  change, a structural one-off a detach. **No admin path binds an
  existing inline row** — the add form binds new rows, an existing row is
  bound by `map_seed --force-styles` (known limitation, design D11).
- **Rollback order**: `app map_templates_materialize` with this image
  (schema-neutral: bound rows become inline; a row still matching its
  fingerprint gets the digest of the inline document, so a plain
  roll-forward binds it again) → previous image (it ignores the extra
  columns, and — `seed_digest` has a DB default — still inserts rows on
  the migrated schema) → optionally the previous `map_seed` (it rewrites
  every style without touching the fingerprints — export customized rows
  first; a roll-forward AFTER this step needs `map_seed --force-styles`
  or `migrate basemaps 0018` first) → later `migrate basemaps 0018` from
  a one-off job (its reverse materializes too). Lanes on an older branch
  that inherit bound rows from the template snapshot serve the POI
  overlays without a document: run the materialize command with a current
  image or rebase. Deploy: `migrate` → `map_seed`, no `martin_sync`.
- **Importance gating** is two data-only hooks: `tile_extra_params`
  (tile-URL suffix; only the cluster parameters the frontend forwards on
  cluster clicks — `importance_threshold`, `cluster_max_zoom`,
  `cluster_radius_m`, `cluster_ref_zoom`; gated places stay clustered)
  and `raw_filter` (full profile; a zoom × importance `step` on the raw
  layer — the frontend must compose authored filters, `setFilter`
  replaces them). Seeded **on** (`seed_lib.POI_BINDINGS`,
  `POI_PRESENCE_SPECS`): the overlays' raw layer starts with the tile
  function's transition zone (`raw_min_zoom = cluster_max_zoom + 1`,
  `_raw_from_the_transition`) and the tiles carry the family's
  graduation line as `importance_threshold` (`AmenityOverlaySpec.graduation`,
  the gate's first value), so places at or above it are raw from there
  and the rest stay in count > 1 clusters — the density grows
  monotonically with zoom (a never-graduating 101 left z12–13 almost
  empty: everything sat in 1-place 50 m cells that neither layer
  draws). The `<family>-presence` rows mirror the overlay's tile URL and
  carry the same ladder one zoom later (names later still); the subset
  twins keep the old floors (`subset_raw_min_zoom`) and the 101 URL. A filter's zoom is the
  floored view zoom (vector sources always reparse overzoomed tiles), so
  stops above the source `maxzoom` are possible. New presence families
  need two frontend edits (no-fade list `PRESENCE_FAMILIES` and the
  selection claims) BEFORE or WITH the backend rows — otherwise an
  overlay fades against its own solid presence twin (deploy the frontend
  first; the seven low-tier rows ship with wodore-frontend #434).
- **Density gate (isolation)** — the within-kind order the importance
  gate cannot give (openspec `within-kind-density-rank`;
  `geometries.config.density`): `isolation_m` is a place's distance in
  metres to the 20th nearest DRAWABLE place of its family (importance ≥
  the family's kind floor `FAMILY_FLOORS`), capped at 3,000 m — a village
  restaurant reads 3,000, a Bern old-town one ~330. It is NOT stored:
  `get_geoplaces_for_tiles` (`geometries.0079`) computes it per tile build
  from the tile's halo (bbox + 3 km) when the request names it in `fields`
  AND carries `isolation_floor=<the family's floor>` — raw features and
  the transition zone's graduated twin carry it, clusters never do (the
  `elevation` rule); every other tile runs the 0078 statements verbatim.
  Per feature the stage ranks the halo rows of its 3×3 block of 400 m
  cells inside the guaranteed radius (one cell), the rest against the
  whole halo inside the cap — exact (0 mismatches against the cross
  product on every benchmark tile), ≈ +40–130 ms per cold city tile, the
  same value from every tile (tile-invariant). Over the pair budget
  (features × halo rows > `PAIR_BUDGET`, 4,000,000 — calibrated by the
  benchmark) a tile is built and cached WITHOUT the property and a
  `WARNING` names it: fail-open, nothing hidden. Style side, all data and
  **disabled in the seed**: `tile_extra_fields` (`,isolation_m`),
  `isolation_floor` in `tile_extra_params` (the one non-cluster name),
  `sort_key` (the density variant ranks isolated places first inside a
  kind), and the density clause beside the importance condition —
  `[">=", ["coalesce", ["get", "isolation_m"], 3000], ["step", ["zoom"],
  T0, z1, T1, …, zN, 0]]`, one top-level clause (zoom only inside the
  `step`: `ungated_filter` and the frontend's twin mirror drop it whole),
  non-increasing thresholds, the last stop = the family's all-raw zoom
  (the frontend's `importanceGateAllRawZoom` takes the maximum — a later
  stop would move a picked member's reveal zoom). The seed gate, the
  template save and the layer save reject a filter or sort key that reads
  `isolation_m` without BOTH the field and the floor on the same row
  (`seed_lib.density_problems`); plates/twins must not read it at all.
  A flip is row data (`POI_DENSITY_LADDERS` holds the starting ladders;
  overlay and presence rows of a family flip together — one tile URL).
  Benchmarks (real data, lane or a staging dump):
  `scripts/lane-run.sh .venv/bin/python scripts/benchmark/poi_isolation_tiles.py`
  (cold tiles with/without the stage, p50/p95, halo rows and plan,
  `--halo`, `--compare` = the design's alternatives, `--guard` = the
  budget sweep) and `poi_density_frames.py` (eligible icons per 360×800
  px frame today vs density, isolation quantiles, `--compare-tiles`
  parity). Changing k / cap / cell / budget is a function-body change:
  bump `VERSIONED_TILE_SOURCES["geoplaces"]["revision"]` with it.
- **Presence tiers and collision priority**: a presence block is one
  symbol layer per band (icon + label, `text-optional`, every POI icon
  `icon-allow-overlap: false`) — no separate label layers. MapLibre
  places later layers first and the later layer wins a collision, so
  `compose_basemap_style` composes `PRESENCE_SERVE_ORDER` (transit,
  health, accommodations, outdoor, restaurant, then the seven low-tier
  families — tourism first, the rest in catalog order — highest priority
  first) in reverse; callers pass blocks in serve order
  (`presence_serve_key`). The composed layer order IS the family priority
  (advisor 2026-12-27, priority-based collision strategy; an always-drawn
  presence was rejected — icons never overlap), bottom → top: low-tier
  presence (minor bands) · rank ≥ 18 place labels + street labels ·
  high-tier presence (transit halts, health, accommodations, outdoor,
  restaurants, tourism) · rank 15–17 place labels · plain rail halts ·
  cities, peaks and villages ≤ 14 (keepers) · MAIN stations from z13.
  `icon-padding` (`_PRESENCE_ICON_PADDING`): 6 px at z12–14, 5 at z15, 3
  at z16, 2 from z17 — the rail/metro bands keep 3. Bern 360×800
  presence-only ≈ 18 / 27 / 39 icons at z13 / 14 / 15. The admin live editor
  composes an edited presence row through the same composer
  (`preview.py` — the old path appended the block at a slug-order point,
  which the explicit serve order and the two tiers had made wrong).
  The high tier sits below the keeper-label band; blocks with
  `wd:placement = street-labels` (bus stops, restaurants, practices,
  bike docks) sit below the first street label and never above the high
  tier. Within a layer the symbol sort key is
  `-(importance × 10 + named)`. Transitland `route_types_basic` arrives
  as `"[0,3]"` over MLT but `"[0, 3]"` over MVT: the mode conditions
  match seven needle spellings. Icon sizes come from `ICON_SIZE_VARIANT`
  (presence 10 → 11 → 12 px, transit bigger — rail/metro 15 → 17 px,
  other station modes 14 → 16 px, bus stops 12 → 13 px — overlay raw
  icons 20 → 24 → 26 px; sprite glyph = 46 px). Halo ladders are scaled
  to those glyphs (`_PRESENCE_HALO_STOPS` 0.5 → 1 px, overlays 0.3 → 1.2):
  the SDF halo is cut at `halo / icon-size` sprite px, so a halo tuned
  for big glyphs merges into a white box on small ones. Presence
  names (owner 2026-12-27): NONE but the MAIN rail/metro stations —
  `length(coalesce(get route_onestop_ids, "")) > 150`
  (`TRANSPORT_PRESENCE_MAIN_IDS_LENGTH`, ≥ ~11 routes: Zürich HB, Bern,
  Basel SBB, Luzern, Genève, Interlaken Ost …), named from z13
  (`TRANSPORT_PRESENCE_MAIN_NAME_ZOOM`). Every other presence layer
  (halts, other stations, stops, all POI families, accommodations) is
  unnamed; the presence templates keep inert optional label bindings
  (`_INERT_LABEL_DESCRIPTION`) so rows bound before 2026-12-27 keep
  validating. The > 45 trailhead tier (Kandersteg …) is gone — those
  stations draw unnamed in the halts band. Draw floors: rail halts z12,
  tram/trolleybus/bus stations z15 (z14 only with the transport
  overlay), stops z16. Round 4 (advisor, 2026-12-24) and the
  priority-based round (advisor, 2026-12-27): the MAIN stations band
  (`wd-basemap-transit-stations`, main stations ONLY) rides the `top`
  placement (`PLACEMENT_TOP`: the END of the composed layer list — placed
  before every other symbol layer, drawn above overlays) FROM z13
  (`TRANSPORT_PRESENCE_MAIN_FLOOR`) — below z13 a main station draws in
  the plain-halts band (`below-overlays`, under the keepers, yielding to
  town labels: "Visp" survives at z12), so no station culls a main label
  at z12 and Bern HB still beats the "Bern" label at z13. Its sort key
  ranks by mode, then route richness. The halts band's plate rings the
  plain halts only (`_transport_presence_halt_plate_filter`); the
  halts' twin publishes the ungated band filter (a main station clicked
  at z12 is named through it), the main band's plate and twin the main
  stations at any zoom. Transitland lists foreign
  operators' copies of Swiss stations (NS International / SNCF "Zürich
  HB" 57 m from SBB's record): inside CH only the `f-u0-switzerland` feed
  draws (`_transport_presence_not_a_foreign_twin`); the passthrough
  cannot merge records, same-feed near-duplicates (comma spellings of
  bus stops) are left to collision culling. Overlay gates fall 10
  importance points per zoom from the graduation bar (floor 45) before
  the family's own ladder (`_graduating_gate`): the tiles are practically
  unclustered from `cluster_max_zoom + 2`, a flat bar there made z13
  show fewer icons than z12. The overlay cluster layer carries NO count
  text (owner 2026-12-27: "don't show the number, just a little bigger"):
  the category icon scaled 1.1× at count 2 → 1.4× at ≥ 8
  (`_CLUSTER_COUNT_SCALE`; the frontend's `-cluster-count` suffix
  convention is only read by the Leaflet fallback). Overlay raw icons
  are collision-aware in the overlay slot (see "Slots and anchors" for
  the village-label rule); the cluster layers get the same slot but
  always draw and never claim. A string starting with `/`
  anywhere in a style is the
  serve-time URL-resolution marker (it is prefixed with the tile host) —
  never use `["/", …]` in an
  expression (use `["*", x, 1/n]`). Changing a layout bumps
  `STYLE_COMPOSITION_REVISION`.

### Hut → geoplace import (accommodation detail parity)

Accommodation/hut detail sheets read the **geoplace** API
(`/v1/geo/places/{slug}`, images `/v1/geo/images/place/{slug}`); the
huts model is being retired. Places linked to a hut (source `wodore`,
`source_id` = hut slug) are filled by
`app import_geoplaces -s wodore --update`:

- schema write: name, location, elevation, types per mode
  (`mode.standard` / `mode.reduced`), bed counts (per-mode
  `GeoPlaceOperation`), opening months (seasonality), **description**
  per language (unless `description` is in `protected_fields`);
- owner → operator party (`merge_owner`; backfills a name the party is
  missing);
- hut sources (Alpsonline, SAC, Refuges.info, OpenStreetMap, …) →
  place source associations stamped `extra.carried_from = "hut"`, with
  `update_policy=protected` / `delete_policy=keep` — informational
  provenance: an importer that resolves a place through
  `GeoPlace.update_or_create` leaves its fields alone (the OSM
  importer's bulk/cleanup/diff/`--drop` paths check no policy; hut
  `<id>`+`props.osm_type` and importer `node/<id>` never match). A
  stamped row follows a corrected hut id; the `wodore` identity row and
  another importer's or an admin's row are never touched;
- hut website → a `uri.website` place link (skipped when `links` is
  protected);
- hut images → `GeoPlaceImageAssociation` (the same `Image` rows, same
  display score; additive — nothing is unlinked).

The API projects bed counts into `extra.capacity` of the type entries
(`categories[]`) and of `kind` — the standard-mode type is only served
as `kind`. Each `sources[]` entry carries the
organization (`slug`, `name`, `fullname`, `logo`, `public`) and its
`link` — the organization's `link_hut_pattern` rendered for the source
id in the request language, in the hut sheet's `Organization.order`
(only when the rendered URL depends on the id/props — an
organization's general page is not a source link; a broken pattern or
config means no link, never an error;
`server/apps/organizations/links.py` is the one renderer, shared with
the hut sheet's source buttons). The place image endpoint serves linked images first (its
pins fast path, no external providers). **The deploy job does not run
this import** — run it by hand after a deploy when hut data should
reach places; re-runs are idempotent.

### Category icon packs (`iconpacks/`)

Map POI icons are authored as iconpilot packs (skill: `iconpilot`), one pack
per contract group: `accommodation`, `transport`, and the Temaki-based packs
(`tourism`, `utilities`, `restaurant`, `shopping`, `groceries`, `food_supply`,
`health_and_emergency`, `outdoor_services`, `services`, `sport`, `automotive`,
`finance`, `administrative`, `populated_place`, `terrain`, `hydrographic`).

- Source of truth: `iconpacks/<group>/pack.json` +
  `icons/<kind>/{color,mono,primitive}.svg`. After every pack change run
  `app category_pack_to_assets --pack <group>` — it regenerates
  `server/apps/categories/assets/<group>/` (svgo, 48px, one final newline —
  what the end-of-file hook demands, the command adds it) from the pack;
  `app category_sync_assets` then upserts those assets into `Symbol` rows and
  links the categories.
- Licenses and colors travel with the assets: a pack's `license` (pack
  default + per-icon overrides, set with `iconpilot license`) and each icon's
  `main_color` are resolved into
  `server/apps/categories/assets/<group>/credits.json` by
  `category_pack_to_assets`. `category_sync_assets` writes a `Symbol` row
  only from the file that **owns** its slug: the kind's file in its group
  (`<parent>/<style>/<slug>.svg`) or a contract group node's own glyph
  (`<slug>/<style>/<slug>.svg` — group nodes are roots or sit directly under
  a map super-root; `map.transport` itself is not one and keeps its color).
  Bytes that differ from the asset are uploaded by a plain sync, then the
  credit (`license/author/author_url/source_url/source_ident`) and the
  category color follow those bytes (colors reach the owning group's node
  and kinds; an owner without a credit entry resets the row to the legacy
  stamp). Fallbacks (a group glyph standing in for a kind, `generic.svg`)
  are linked, never rewritten — shared rows such as `parking` (transport
  artwork, also linked from `automotive`) stay what their owning pack made
  them; a missing fallback row is created with the group glyph's credit.
  Two packs may ship one row only with identical bytes (`groceries` /
  `food_supply`): different glyphs abort the sync — which pack wins is an
  owner decision (`restaurant` → the accommodation pack; the restaurant
  pack ships no copy). Superseded files stay in storage (cached hut
  responses and the SVG redirects reference them for up to a week) until a
  GC pass with a grace period removes them. SPDX
  ids resolve to the curated registry slugs (`CC0-1.0` → `cc-zero-1.0`,
  `LicenseRef-Wodore-Owned` → `copyright`; `server/apps/licenses/spdx.py`).
  Groups without credits (accommodation, the Flaticon-era assets)
  keep the legacy `flaticon_premium` stamp and their migration-set colors.
  Needs an iconpilot that knows the `license` field (older CLIs reject the
  packs: "additionalProperties 'license'").
  `prettier` (pre-commit) rewraps `pack.json`; iconpilot saves it in its own
  layout again — that formatting churn is expected, values are what count.
- **Map overlay menu icons come from categories**: `/v1/map/layers` serves `icon_url`
  + `icon_color` — the mono glyph of the layer's category (its `primary`, else
  first `legend`, else first `filter` `MapLayerCategory` link); `MapLayer.icon` is a
  nullable icon-library override (`symbols.Icon`) that wins over every category.
  The seed carries no icon-library strings any more (`icon_badge` is untouched).
  The route/area overlays (trails, cycling, MTB, ski, snowshoe, steep slopes,
  wildlife, guard-dog pastures) take theirs from the root vocabulary `overlays`
  (migration `categories.0029`, glyphs from `iconpacks/overlays`) — a root on
  purpose: everything below `map` is a POI category tree (`martin_sync` sprites,
  kind contracts, the OSM import's group lookup).
- Bulk file replacement on `Symbol` rows: never `svg_file.save(…, save=True)`
  followed by `instance.save()` on an existing row in a command — the project
  runs `django-cleanup` globally and its `post_save` hook deletes the previous
  file **unconditionally** (no reference check; it even removed the file on a
  same-content re-save). A stored file serves every category that links the
  row (fallback rows stand in for many kinds), so write through the field's
  storage and repoint the
  row with a query update (`category_sync_assets._replace_file`); superseded
  files stay in storage for the GC pass, never deleted at sync time.
- Temaki packs (2026-12): mono glyphs are adopted from open sets at pinned
  refs — Temaki (CC0) first, otherwise the icon the OSM tagging schema
  assigns to the kind's tag (Maki, CC0; Font Awesome Free, CC BY 4.0); the
  ref and per-icon source live in the pack `license` entries and in
  `pack.json` (`provenance.source`, icon `description`). Color = the same
  silhouette in the kind's `main_color`
  (all ≥ 4.7:1 against the pale basemap), primitive = a plain circle.
  `Category.color` = `main_color` via migration `categories.0028`
  (snapshot-reversible; parity-tested against the manifests; rows created
  later get it from `credits.json` through the sync). Re-run `map_seed` after deploying so
  overlay styles pick the colors up.
- iconpilot CLI: `new`/`add` accept `_` in names since iconpilot main
  (2026-12-06); the Temaki packs predate that, so packs with underscore slugs
  carry a kebab `--name` (`food-supply` in `iconpacks/food_supply/` — keep it:
  Iconify prefixes allow no `_`; assets map by *directory*). Adopted 15-grid
  artwork cannot meet the hand-drawn thresholds (`max_nodes`, 0.5 grid): those
  packs carry documented `waive` records instead of redraws. State
  (status/chosen/comments) is written by `iconpilot decide` only — never by
  hand.
