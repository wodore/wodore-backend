# Proposal: merge-transitland-duplicate-stations

## Why

The transport overlay and its basemap presence read Transitland's stops
tileset through a Martin **passthrough** (`transitland_stops`). Transitland
keeps one record per feed, so a station is several records: Zürich HB is six
(SBB's station, DelFi's and Trenitalia's stop entries, NS International's and
SNCF's stop areas, and SBB's own tram/bus hub "Zürich, Bahnhofplatz/HB"),
Basel SBB five, Bern five, and the Swiss feed alone lists many stations twice
under its two naming conventions ("Zürich, Binz" / "Zürich Binz", "Bern" /
"Bern, Bahnhof"). Collision culling hides the copies only while their icons
overlap (roughly to z15); above it a station draws twice and the chooser
lists it twice. The presence's Swiss-feed drop (#632) is a style workaround
that covers station-typed foreign copies inside Switzerland in the passive
layers only — not the interactive overlay, not stop-typed copies, nothing
outside Switzerland and no same-feed pair.

Nothing in the serving chain merges today: Martin's passthrough proxies
Transitland's bytes and its post-processing only converts encodings and bakes
terrain, MapLibre expressions cannot compare features, Transitland has no
cross-feed identity. The first version of this change therefore proposed a
materialized, refreshed copy — a `transit` app, a z12 crawl, a new scheduled
consumer of the Transitland tile quota, 2–2.5 days.

**Owner direction (2027-01-01): "Keep it simple now; later I need transit as
geoplaces anyway."** A stored copy that Phase 2 replaces with geoplaces is
throw-away work. The change is now a **two-phase plan**: an on-the-fly merge
proxy for now, transit as geoplaces later, and the legal groundwork
Interline's terms require before the transport layer goes live on either.

## What Changes

### Phase 1 — on-the-fly merge proxy (now)

- **A tile endpoint in front of Transitland.**
  `GET /tiles/transitland_stops/{z}/{x}/{y}.pbf` (z11–14), a plain Django
  view. A z12–z14 request loads the **z12 parent tile and its eight
  neighbours** from Transitland (a z11 request the z11 tile and its
  neighbours), decodes them, merges, and serves the features of the
  requested tile — z13/z14 are resampled from the z12 grid. No copy of the
  stops is stored; only tiles are cached (`transitland_tile_cache`, the
  `availability_tile_cache` pattern, TTL in days). No crawl, no schedule,
  no stop model.
- **The merge** — the rules of the first version, unchanged: candidates are
  stations and standalone stops within 150 m with a station on one side;
  linked by normalized-name equality (rule A — case-folded, accent-stripped,
  `ae/oe/ue` transliteration), by equality once generic station qualifiers
  are dropped (rule B — bahnhof, gare, stazione …), or by two feeds'
  heavy-rail records within 30 m (rule C). Clusters are transitive and
  anchored on their winner; the winner is chosen by mode rank, then route
  count, then station over stop, then the home feed, then spelling — so
  "Zürich HB" beats "Zuerich HB" and "Bern" (rail, 52 routes) beats "Bern,
  Bahnhof" (bus, 69 routes). The winner keeps its `onestop_id`, name,
  position and feed and gains the union of route types, route ids and
  agencies. `routes` — a JSON blob no consumer reads and two thirds of the
  attribute bytes — is not served.
- **Wiring.** `martin_sync` renders the `transitland_stops` passthrough
  with the proxy as its upstream when `TRANSITLAND_PROXY_UPSTREAM` is set,
  and exactly as today (Transitland direct, `apikey` header) when it is
  not. Source id, `.mlt` URLs, `encoding: mlt`, cache headers and CDN tags
  do not change: Martin converts the proxy's MVT the way it converts
  Transitland's today. The Transitland key no longer sits in Martin's
  generated config: the proxy reads it from the Django settings (#635).
- **Neighbourhood-complete.** Merging "within the requested tile" fails at
  tile borders — measured on 2027-01-01, 4 of 32 neighbour pairs around
  eight cities disagree, because a 52 m pair straddles a border as soon as
  the border runs between the two records. The proxy merges over the 3×3
  neighbourhood instead: zero disagreements measured.
- **Caching and rotation.** A per-tile DB cache (raw upstream tiles and
  merged results, default TTL four days, stale-while-revalidate, the merge
  revision in the key), so Transitland sees at most one request per upstream
  tile per TTL — for a zoomed-in map session a fraction of today's
  passthrough. The source joins `VERSIONED_TILE_SOURCES`, so a rule revision
  rotates every `?v=` at once.
- **Fallback.** Any failure (upstream, decode, merge) serves Transitland's
  own tile for the requested zoom unmerged — today's bytes — and caches
  nothing. An unset setting keeps an environment on the direct passthrough.
- **Styles.** The presence's foreign-feed drop retires: the proxy absorbs
  every station-typed foreign copy of the sample, and the drop would hide
  the rare foreign-record winner. No other style changes.
- **Legal and attribution** (Interline's Terms of Service of 2025-05-09 and
  transit.land/terms, read on 2027-01-01): the catalog attribution links
  "Transitland" to `https://www.transit.land/terms` (today the homepage);
  a per-feed licence audit of the feeds in the covered region precedes
  go-live; the app gets terms of use carrying the licensor liability
  disclaimer the ToS requires (none exist today — the frontend ships a data
  policy only); the stops stay tile-only, never a standalone data API.

### Phase 2 — transit as geoplaces (later; sketched in `design.md` D11)

Stops become `GeoPlace` rows of the `transport` domain with their transit
details in `extra`, one source association per feed. The merge becomes an
import-time dedupe (as for hotels and restaurants: the absorbed records
become further sources of the winning place), tiles come from
`get_geoplaces_for_tiles` (`category_tree=transport`), and the proxy, its
cache and the passthrough are retired. Phase 2 is proposed as its own change
when the time comes; nothing of Phase 1 is required for it except the merge
rules and the recorded fixtures, which are written to be lifted.

### Options at a glance

Evidence and costs are in `design.md` (D1). Effort is an estimate for this
repo's standards (pyrefly strict, tests, OpenSpec).

| #   | Where the merge lives                     | Real merge? | New scheduled load / data                | Effort  | Verdict                          |
| --- | ----------------------------------------- | ----------- | ---------------------------------------- | ------- | -------------------------------- |
| P   | **On-the-fly proxy** (Phase 1)            | yes         | none — per-tile cache only               | ≤ 1 d   | **recommended now, retired by G** |
| M   | Materialized copy + refresh (z12 crawl)   | yes         | yes — a crawl per refresh, a `transit` app | 2–2.5 d | deferred: this is Phase 2's shape |
| S   | Style filters + collision (status quo)    | no          | none                                     | hours   | stays only until P is live        |

P costs a day, changes nothing a client can see, and every piece of it
(rules, codec, fixtures) is reusable in Phase 2. M is the right end state
but the wrong thing to build twice.

## Capabilities

### New Capabilities

- `transitland-stop-merge`: the on-the-fly merge proxy — the tile endpoint
  and its request path, the neighbourhood-complete merge (scope, radius,
  name matching, clustering, winner, served content), the per-tile cache and
  its freshness, the upstream switch with automatic fallback and `?v=`
  rotation, the attribution and licence constraints, and the retirement of
  the presence's foreign-feed drop.

### Modified Capabilities

(none — the presence's foreign-feed filter is a seed detail of the transport
presence style, not a spec'd requirement; its retirement is part of this
capability's rollout and a `map_seed`, with no API change. Phase 2 will
modify the geoplace capabilities and is not specified here.)

## Impact

- **Phase 1 code**: a package `server/apps/basemaps/transit_tiles/`
  (`merge.py` — pure rules; `mvt.py` — reader and writer for point tiles;
  `cache.py` — the tile cache; `views.py` — the endpoint; the audit and
  benchmark commands), one `basemaps` migration creating
  `transitland_tile_cache`, the route in `server/urls.py`, settings
  `TRANSITLAND_PROXY_UPSTREAM` / `TRANSITLAND_PROXY_CACHE_TTL_DAYS` /
  `TRANSITLAND_PROXY_UPSTREAM_TIMEOUT` through the env registry (the key
  stays `TRANSITLAND_API_KEY`).
- `martin_sync` (`server/apps/huts/management/commands/martin_sync.py`):
  the `transitland_stops` switch; `basemaps/tile_assets.py`: the source
  joins `VERSIONED_TILE_SOURCES`; `basemaps/seed_lib.py`: the foreign-feed
  drop retires (`STYLE_COMPOSITION_REVISION` bump, `map_seed`);
  `basemaps/management/commands/map_seed.py`: the Transitland attribution
  links.
- **Environments**: one internal URL per environment where Martin runs
  (`TRANSITLAND_PROXY_UPSTREAM`: the backend service in k8s — a burginfra
  value; `host.docker.internal` plus `extra_hosts` for the shared dev
  stack and the lane martin). Opt-in: empty is today's configuration.
- **No API version, no frontend change.** Same source id, layer name,
  properties, serialization and `promoteId`; the proxy's own URL is an
  origin-internal address behind Martin.
- **Legal**: the attribution link fix, the feed licence audit, the terms of
  use with the licensor disclaimer, and the tile-only exposure are tasks of
  Phase 1 — the gaps exist today (the passthrough has served Transitland
  data since #452 without them).
- **Phase 2** (later, separate change): an importer, `GeoPlace` rows and
  source associations, the tile function's transit properties, the styles
  re-pointed to `geoplaces`, the removal of the proxy and the passthrough.
