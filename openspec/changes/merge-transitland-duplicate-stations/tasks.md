# Tasks

Phase 1 (the proxy) is sections 1–7; section 8 is the Phase 2 outline and
is not executed by this change. Numbers in brackets are the acceptance
targets; the figures in parentheses are the 2027-01-01 prototype
measurements they are derived from.

## 1. Merge rules and codec (`server/apps/basemaps/transit_tiles/`)

- [ ] 1.1 `mvt.py`: the dependency-free reader (point features, string and bool values — every Transitland attribute is a string except the boolean `location_type`) and writer (Tile → Layer → Feature, MoveTo point geometry, zigzag varints, extent 4096) ported from the investigation tooling; round-trip test against one recorded tile
- [ ] 1.2 Fixtures under `tests/fixtures/transitland/`: two recorded 3×3 z12 blocks (Zürich 2145/1434 and Bern 2132/1441) and the four border pairs of D4, stored lean (without `routes`) and gzipped, plus the 63-tile z14 sample's cluster list (39 clusters, the must-not-merge negatives)
- [ ] 1.3 `merge.py` — pure functions, no I/O: `normalize_name`, `names_match` (normal form equal or equal under the `ae/oe/ue` transliteration), `strip_qualifiers`, candidate scope (stations + standalone stops, a station on at least one side), 150 m haversine radius, pair finding on a grid (≤ 1 ms per tile; the naïve loop is 3–35 ms), `FEED_EXCLUSIONS` (D10 b, empty until the audit says otherwise)
- [ ] 1.4 Rules A (name), B (qualifier-insensitive), C (different feeds, both rail, ≤ 30 m); union-find clustering; winner-first anchor radius (members farther than 150 m from the winner split off); winner ranking (mode rank → route count → station over stop → home feed → non-ASCII spelling → name, id); the served projection (union of `route_types_basic`, `route_types`, `route_onestop_ids`, `agencies`, `agency_onestop_ids` in Transitland's `"[2, 3]"` spelling; every other attribute unchanged; `routes` omitted; platforms untouched)
- [ ] 1.5 `TRANSITLAND_MERGE_REVISION = 1` — bumped with every change to the rules, the projection or the encoder; folded into the cache key (2.4) and the tile-source version (3.4)
- [ ] 1.6 Tests from the recorded sample: every scenario of the spec — Zürich HB (six records), Bern, Basel SBB, Basel Bad Bf, Basel St. Johann / "Bâle Saint-Jean", Genève / "Genève Cornavin", Chur, Lugano (FLP stays), St. Gallen, the comma pairs, the Lancy-Pont-Rouge split, the must-not-merge neighbours, determinism (same input, same winners), and the four border pairs merged identically from both tiles of the pair

## 2. Tile builder and cache

- [ ] 2.1 Migration creating `transitland_tile_cache` (`kind`, `z`, `x`, `y`, `revision`, `payload bytea`, `meta jsonb`, `created_at`, `expires_at`; primary key on the five key columns, index on `expires_at`) and the unmanaged model over it (the `availability_tile_cache` pattern); reverse migration drops it
- [ ] 2.2 The builder: requested tile → parent (z12–z14 → the z12 parent; z11 → the z11 tile); the nine raw rows of the 3×3 neighbourhood from the cache or from Transitland (concurrent, `apikey` from the `TRANSITLAND_API_KEY` setting, `TRANSITLAND_PROXY_UPSTREAM_TIMEOUT` default 4 s, two retries on 5xx, none on 401/403/429); union by Transitland feature id; merge over the union; keep the parent's own features (winners with their union, unmerged candidates, platforms); a tile without candidates skips the neighbourhood; **all or nothing** — no merged row unless all nine tiles loaded, decoded and passed the schema check (`onestop_id`, `stop_name`, `location_type`, geometry required)
- [ ] 2.3 Resampling and encoding: the z12 row re-encoded for a z12 request; for z13/z14 the features with child coordinates in `[−80, 4176]` px (`child_px = (parent_px − offset · 1024) · 2^(z−12)`), MVT `application/x-protobuf` [p95 ≤ 100 ms per request; 19 ms from a pickled row, 52–70 ms from MVT bytes]
- [ ] 2.4 Cache semantics: `TRANSITLAND_PROXY_CACHE_TTL_DAYS` (default 4) for raw and merged rows; an expired row serves while one request rebuilds under a lock (Django's cache framework), the others get the stale answer; a stale row serves on upstream failure for up to 7 days past expiry; rows older than that are deleted on every write of the table; rows of another revision are never read
- [ ] 2.5 Fallback chain and logging: stale merged row → Transitland's own tile at the requested zoom, unmerged, not cached → 503; `X-Wodore-Transit: merged | stale | passthrough`; one structured log line per built tile (parent, upstream fetches vs cache reads, features, candidates, clusters, absorbed, split-off, durations) and a WARNING per fallback (reaches Sentry)
- [ ] 2.6 Tests with a stubbed upstream (a fake tile server over the recorded blocks and an upstream-call counter): the 21 tiles of one z12 family cost one build and nine upstream fetches, the second request for any of them none; a neighbour's raw row is reused (no second fetch for the same upstream tile); concurrent requests past the expiry trigger exactly one refresh; a failed neighbour tile → no merged row, the unmerged upstream tile answered, a WARNING; a schema violation → the same; a revision bump rebuilds; z11 is served from the z11 tile and its neighbourhood; z outside 11–14 → 404

## 3. Endpoint and switch

- [ ] 3.1 The view and its route `tiles/transitland_stops/<int:z>/<int:x>/<int:y>.pbf` in `server/urls.py` (a plain public view, not under `/v1/`): coordinate range validation, `Cache-Control: no-store`, no query parameters, no CORS needed (Martin is the only caller); `Vary` removed (the locale middleware stamps `Accept-Language` on every response)
- [ ] 3.2 Settings through the env registry in `server/settings/components/common.py`: `TRANSITLAND_PROXY_UPSTREAM` (default empty), `TRANSITLAND_PROXY_CACHE_TTL_DAYS` (4), `TRANSITLAND_PROXY_UPSTREAM_TIMEOUT` (4); `config/.env.template` section with the three; no key outside the existing `TRANSITLAND_API_KEY` (#635)
- [ ] 3.3 `martin_sync`: with `TRANSITLAND_PROXY_UPSTREAM` set, the `transitland_stops` entry gets `url: <upstream>/transitland_stops/{z}/{x}/{y}.pbf` and loses its `apikey` header, everything else unchanged; unset → byte-identical to today; the command logs which form it wrote; `tile_server/config/martin.yaml` comment; `tests/apps/huts/test_martin_sync_config.py` pins both forms (no `apikey` anywhere in the generated file when the proxy is on)
- [ ] 3.4 `basemaps/tile_assets.py`: `transitland_stops` in `VERSIONED_TILE_SOURCES` with `revision: TRANSITLAND_MERGE_REVISION` and no table dependencies; test that the three transport sources' tile URLs carry `?v=` and that the version changes with the revision
- [ ] 3.5 `robots.txt`: disallow `/tiles/`
- [ ] 3.6 Plumbing: `docker-compose.yml` martin service `extra_hosts: ["host.docker.internal:host-gateway"]`; `scripts/lane-martin.sh` passes `--add-host=host.docker.internal:host-gateway` to the martin container and renders `TRANSITLAND_PROXY_UPSTREAM=http://host.docker.internal:<lane dev-server port>` into the lane's `martin_sync` copy; `AGENTS.md` (§ No-Infisical mode, § Tiles)

## 4. Benchmarks and verification

- [ ] 4.1 `app transitland_merge_benchmark --tiles 12/2145/1434,… --repeat N`: p50/p95 of decode (one raw tile), pair finding, merge (3×3 union), encode (merged row), request path per child zoom from a pickled and from an MVT row, full build from cached raw rows [p95 ≤ 1 s CPU; ≈ 0.4–0.5 s measured], cold build including network [p95 ≤ 3 s]; decides the merged-row format (2.3)
- [ ] 4.2 `app transitland_merge_audit --tile 12/x/y --ring 1` (or `--bbox … --max-tiles N`, `--json`): builds tiles and neighbours in-process, compares every feature both serve (winner and properties identical — expected zero disagreements), lists the clusters with rule and distance, and lists every station-typed foreign-feed record inside a country that remains unmerged (the drop-redundancy check of 5.1) and every cluster whose winner is a foreign record (Q5)
- [ ] 4.3 Staging after the switch: benchmark and audit output recorded in the PR (Zürich, Bern, Basel, Genève, Lugano, Chur, St. Gallen, Zug, Luzern and a 10×8 mixed block); frames of Zürich HB at z16 and of Zürich Wiedikon, Zollikon, Worblaufen and Baar across their z12 borders at z15 and z17; the MLT path through Martin (`querySourceFeatures` on a `.mlt` tile shows one Zürich HB with the unioned route types); the served z14 tile's size against the passthrough's 0.47 MiB
- [ ] 4.4 Upstream accounting on staging: the proxy's daily upstream-fetch count from its logs for a week, against the tile views in the same week — the number for Q2 and for Phase 2's quota arithmetic

## 5. Styles

- [ ] 5.1 After 4.2 lists no unmerged station-typed foreign record in CH: remove `_transport_presence_not_a_foreign_twin` from the three station filters in `seed_lib.transport_presence_style`, bump `STYLE_COMPOSITION_REVISION`, update `tests/apps/basemaps` (the foreign-feed scenarios become merge scenarios of `transit_tiles`); otherwise list the residuals and keep the drop until the rules catch them
- [ ] 5.2 `app map_seed` on staging, then production, after the proxy is switched on in that environment (order per D7); frames of Bern, Zürich and Basel with the presence on, compared with the passthrough

## 6. Legal and attribution (gate for the production switch)

- [ ] 6.1 Attribution link: `map_seed.py` — the Transitland source row and the `transport-stops` legend link point at `https://www.transit.land/terms` (Interline ToS and transit.land/terms: the attribution must link the terms page); the existing `ExternalLink` rows updated in place so no homepage link survives a re-seed; the TileJSON `attribution` in `tile_server/config/martin.yaml` gets the same href; test that the catalog's transport attribution carries the terms URL
- [ ] 6.2 Feed licence audit (CH + neighbours): enumerate the feeds the merged tiles of the covered region carry (`feed_onestop_id`, operator, agencies — 4.2 lists them); for each — SBB / `f-u0-switzerland`, ÖBB, Trenitalia and Trenord, SNCF, NS, DelFi, the French and Italian regional feeds at the borders, CFL/SNCB if present — record Transitland's feed-registry licence flags, the operator's GTFS licence terms and any attribution text the terms page requires in `docs/transitland-feeds.md`; feeds that forbid redistribution or derived products, or need an attribution the catalog cannot show, go into `FEED_EXCLUSIONS` (1.3) with a revision bump; attribution texts to show go into the catalog's legend links
- [ ] 6.3 Terms of use (owner + legal; the app has none — the frontend ships `/data-policy` only): a terms document in de/en/fr/it carrying the licensor liability disclaimer Interline's ToS requires ("a disclaimer of all liability of Interline (or generally, your 'licensors')"), the as-is/no-warranty statement for third-party data, the third-party data and ODbL notes and the attribution list; linked next to the data policy and from the account flow (frontend change, separate PR)
- [ ] 6.4 Tile-only exposure: confirm the stops are served as the map's tiles and nothing else — the proxy answers `{z}/{x}/{y}` at z11–14 only, no feature/lookup/bbox/JSON endpoint, the path is outside `/v1/` and the OpenAPI schema, `robots.txt` disallows `/tiles/`, the endpoint's own URL is `no-store` behind Martin; nothing about the stops in `llms.txt` or the API docs

## 7. Documentation and rollout

- [ ] 7.1 `AGENTS.md` § Tiles: the proxy, the endpoint, the three settings, the TTL, the cache table, the audit and benchmark commands, the lane workflow (`lane-martin` + the dev server), the rollout order (deploy → verify → `map_seed`) and the rollback (unset the setting + `martin_sync`), the legal notes (attribution link must stay on `/terms`; feed exclusions)
- [ ] 7.2 burginfra: `TRANSITLAND_PROXY_UPSTREAM=http://wd-backend-api.<namespace>.svc.cluster.local:8008` for staging and production in the env the migrate job's `martin_sync` reads (Q7)
- [ ] 7.3 Production switch once 6.1–6.4 are done: the value, deploy, 4.3's checks, `map_seed`; rollback per D7

## 8. Phase 2 — transit as geoplaces (later; its own change, not executed here)

Sketch per `design.md` D11 — the shape it will take:

- `GeoPlace` rows of the `transport` domain (kind = the most defining mode's kind, `extra` = the Transitland transit details, `importance` from the route count, `protected_fields`), one `GeoPlaceSourceAssociation` per feed record with the raw record in `source_props`
- the import resolves records through `GeoPlace.update_or_create` with the same rules A/B/C — the absorbed records become further sources of the winner (the hotel/restaurant pattern); `merge.py` and the fixtures of section 1 are lifted unchanged
- a refresh command over the z12 3×3 tiles of a bounds on a django-q2 schedule (the crawl and quota arithmetic of the first version) — the point where the Transitland tier matters again
- `get_geoplaces_for_tiles` gains the transit projection (`category_tree=transport`; `onestop_id` as the feature id, `route_types_basic` in the spelling the styles and the popup read, a parent marker); the three transport sources re-point to `geoplaces`
- the transport selection entry and popup become a geoplace entry with a transit detail sheet; the place slug provides the deep link
- retirement: unset `TRANSITLAND_PROXY_UPSTREAM`, remove the `transitland_stops` passthrough, delete `basemaps/transit_tiles/` and the cache table

## Decisions to take before the production switch

- [ ] Q1 taste calls on rules B and C, the qualifier list and the radii (defaults stand)
- [ ] Q2 cache TTL: four days (default) or one
- [ ] Q3 the z12 position lattice for the z17+ boarding positions (or the second data path)
- [ ] Q4 legal: who writes the terms of use; the feed audit's outcome
- [ ] Q5 the home feed's rank in the winner ranking
- [ ] Q7 the burginfra value and its timing
