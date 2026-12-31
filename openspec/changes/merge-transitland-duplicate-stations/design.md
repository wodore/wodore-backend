# Design: merge-transitland-duplicate-stations

## Context

Everything below was read in code on `main` at `41a9d94d74` (PR #632) and —
where marked *measured* — probed on 2026-12-31 against the staging
passthrough, `https://tiles.stg.wodore.com/transitland_stops/{z}/{x}/{y}`,
with a dependency-free MVT reader (this machine holds no Transitland key;
the staging tile server injects it upstream). Transitland's tiers and prices
are from `transit.land/plans-pricing` and its vector-tile / REST docs the
same day; Martin's capabilities from `maplibre.org/martin` (postprocessing,
passthrough). Frontend facts are from `wodore-frontend-quasar` at
`origin/main` (`ffc629018`).

### The source today

* `tile_server/config/martin.yaml` → `martin_sync/config/martin.yaml`
  (`app martin_sync`) defines `passthrough.sources.transitland_stops`:
  `https://transit.land/api/v2/tiles/stops/tiles/{z}/{x}/{y}.pbf`, the
  `apikey` header resolved from the `TRANSITLAND_API_KEY` setting,
  `format: mvt`, z11–z14, Martin's in-memory cache, `Cache-Control: public,
  max-age=345600, stale-while-revalidate=345600` (4 days), `convert_to_mlt:
  auto`. Transitland rebuilds the tileset daily.
* Three style families read it under `promoteId: onestop_id`, source layer
  `stops`: the transport overlay (full, 9 layers; subset, 6 layers —
  `seed_lib._transport_style_base` / `transport_style`) and the transport
  presence (`transport_presence_style`, four bands with plates, twins and
  hover plates). They read `stop_name`, `location_type` (`== 1` = station),
  `parent_station` (`has` only), `route_types_basic` (seven `in` needles per
  mode — `"[2, 3]"` and `"[2,3]"` spellings), the LENGTH of
  `route_onestop_ids` (route-count proxy: > 20 = real station, > 150 =
  main station), `adm0_iso` and `feed_onestop_id` (the presence's
  foreign-feed drop), `onestop_id` (identity).
* The frontend reads four properties (`WdTransportPopup.vue`,
  `selection/entries/transport/modes.ts`, `selection-store.ts`):
  `stop_name`, `onestop_id`, `operator_name` and `route_types_basic`
  (parsed as a JSON array). Nothing persists an `onestop_id` (no deep link —
  "D10 reserves the pattern").
* The presence drops foreign-feed records inside Switzerland
  (`_transport_presence_not_a_foreign_twin`: `adm0_iso = CH` and
  `feed_onestop_id ≠ f-u0-switzerland`) in its three STATION bands; the
  stops band, the whole interactive overlay and everything outside
  Switzerland are uncovered.

### What a tile carries (*measured*)

* 20 attributes — the public docs list 13: `stop_id`, `stop_name`,
  `location_type`, `onestop_id`, `feed_onestop_id`, `feed_version_sha1`,
  `parent_station`, `adm0_name`, `adm0_iso`, `adm1_name`, `adm1_iso`,
  `agencies`, `agency_onestop_ids`, `route_onestop_ids`, `route_types`,
  `route_types_basic`, `routes`, `operator_name`, `operator_short_name`,
  `operator_onestop_id`. The MVT feature `id` is Transitland's internal,
  explicitly unstable id.
* `location_type` is encoded as a **boolean** (`true` = station, `false` =
  stop/platform); only 0 and 1 occur in the sample.
* `parent_station` is a JSON blob of the whole parent record (233 B per
  record on average); `routes` is a JSON blob of every route object (2.7 KB
  of the 3.4 KB an average record carries — 79 %). Neither is read by any
  consumer. A z12 urban tile weighs 1.6–1.9 MB uncompressed (Bern 1.72,
  Genève 1.91, Zürich 1.62; a rural one 0.47); a z14 city tile is 1.36 MB as
  MVT and 0.47 MB as MLT.
* **z12 is complete, z11 is sampled.** For four z12 tiles (Zürich, Bern,
  Genève, Zug area) the union of the 16 z14 children contained no station
  missing from the parent (238/230, 254/246, 269/264, 140/133 stations —
  the parent has a few buffered extras). A z11 tile carries 39 % of the
  stations of its four z12 children. A z12 crawl therefore captures the
  whole dataset at 1/16 of the z14 request count.
* **`onestop_id` is not a key.** 4,891 records in the sample → 4,069 ids;
  780 ids sit on more than one record — 752 of them inside the Swiss feed,
  where a stop area and its platform(s) share the id derived from name and
  cell. Feeds share ids too: SBB's and DelFi's "Zürich HB" are both
  `s-u0qjd2fvck-zürichhb`.

### The duplicates (*measured*)

Sample: the 3×3 z14 tile block around Zürich, Bern, Basel, Genève, Lugano,
Chur and St. Gallen — 63 tiles, 4,891 records, 1,198 stations.

Transitland holds one record per feed; a station served by foreign
operators is listed again by each of them, under that operator's name:

| Station (home record)                      | Copies                                                                                                                  |
| ------------------------------------------ | ----------------------------------------------------------------------------------------------------------------------- |
| Zürich HB (SBB, 101 routes)                | SNCF "Zuerich HB" 1.8 m · DelFi "Zürich HB" (stop-typed, 19 routes) 0.0 m · Trenitalia-Liguria "ZUERICH HB" (stop) 20.6 m · NS "Zürich HB" 56.7 m · SBB tram/bus hub "Zürich, Bahnhofplatz/HB" (36 routes) 123.1 m |
| Bern (52 routes)                           | SNCF "Bern" 1.5 m · DelFi "Bern" (stop) 0.0 m · SBB bus hubs "Bern, Hauptbahnhof" 49.5 m and "Bern, Bahnhof" (69 routes) 114.9 m |
| Basel SBB (61 routes)                      | SNCF 1.6 m · DelFi (stop) 0.4 m · NS 43.3 m · SBB bus hub "Basel, Bahnhof SBB" 111.6 m                                 |
| Basel Bad Bf (27 routes)                   | NS 65.1 m · DelFi rail (stop) 66.9 m and bus (stop) 76.0 m · a second SBB record, 1 route, 111.0 m                       |
| Basel St. Johann (2 routes)                | SNCF "Bâle Saint-Jean" 16.1 m · SBB bus hub "Basel, Bahnhof St. Johann" 32.0 m                                          |
| Genève (42 routes)                         | SNCF "Genève Cornavin" 1.8 m · SBB bus hub "Genève, gare Cornavin" 53.3 m                                               |
| Genève-Sécheron, Genève-Eaux-Vives, Genève-Champel, Lancy-Pont-Rouge | SNCF copies 0.0–0.8 m (Lancy 114.9 m), each with an SBB bus hub "…, gare"                                      |
| Chur (31 routes)                           | NS "Chur" (no routes) 83.9 m · DelFi "Chur" (stop) 0.6 m · SBB bus hub "Chur, Bahnhofplatz" (32 routes) 75.4 m         |
| Lugano, Paradiso                           | Trenord (stop) 53.5 / 90.5 m · DelFi (stop) 0.0 m · Trenitalia "LUGANO" (stop) 35.2 m · SBB bus hub "Lugano, Stazione" |
| St. Gallen (32 routes), St. Gallen St. Fiden | DelFi "St. Gallen(CH)" / "St. Gallen(CH), St. Fiden" (stops) 0.0 m · ÖBB "St. Gallen Bahnhof" (stop, twice) 36.8–41.7 m · SBB bus hub "St. Gallen, Bahnhof" (34 routes) 56.6 m |

PR #632 counted "22 foreign-feed copies against 1183 Swiss-feed stations";
this sample has 13 station-typed copies inside Switzerland plus the
stop-typed ones above (DelFi, Trenord, Trenitalia, ÖBB, Flixbus), which the
presence's drop does not see because it filters the station bands only.

Inside the Swiss feed the two naming conventions produce pairs — the rail
station "Place" or "Place Station" and the stop area "Place, Station" — in
the sample ten "comma spellings" among stations: Zürich, Binz / Zürich Binz
(22.7 m), St. Gallen, Schülerhaus / St. Gallen Schülerhaus (8.3 m), St.
Gallen, Birnbäumen (13.0 m), Basel, Dreispitz / Basel Dreispitz (65.0 m),
Zürich, Friesenberg / Zürich Friesenberg (68.0 m), St. Gallen, Riethüsli
(79.2 m), Chur, Wiesental (78.9 m), St. Gallen, Notkersegg (85.7 m), Zürich,
Saalsporthalle / Zürich Saalsporthalle (117.8 m), Basel, Schifflände (127.3
m) — plus the tram/bus hub named after its rail station with a generic
qualifier ("Zürich Stadelhofen, Bahnhof" 39.7 m from "Zürich
Stadelhofen", "Bern, Bahnhof" from "Bern"). Other feeds carry their own
duplicates (two DelFi "Basel Bad Bf" 90 m apart; the French regional feed
lists Geneva's border stops twice, 16–83 m apart, as standalone stops).

Of 513 station/standalone-stop pairs within 150 m, 430 have a station on at
least one side; the rules in D3 link 104 of them into **39 clusters that
absorb 69 of the 1,272 candidate records** (sizes 2 × 23, 3 × 9, 4 × 1,
5 × 5, 6 × 1); the other 326 stay unlinked — distinct neighbouring stops
("Lugano, Piazza Molino Nuovo" and "… Nuovo 2" 81 m apart, "Paradiso,
Stazione/Scuole" next to "Paradiso, Stazione") and a few copies that only
a name rule cannot catch ("Basel, Badischer Bahnhof", the bus hub of Basel
Bad Bf, 96 m).

### Why nothing merges at serve time

* **Martin.** A passthrough proxies tiles from an upstream HTTP tile
  server: Martin fetches each tile and serves the bytes. The post-processing
  pipeline has exactly four steps — `convert_to_mlt`, `convert_to_mvt`,
  `convert_to_hillshade`, `convert_to_contour`; none filters or rewrites
  features, and a function source can only run SQL against our database.
* **MapLibre.** Expressions evaluate one feature at a time; the only
  cross-feature mechanisms are collision (which the styles already use:
  `symbol-sort-key` prefers stations and, in the presence, the route-richest
  record) and `feature-state` written by client code. Neither unions
  attributes, and the Leaflet subset has no feature-state.
* **Transitland.** Records are per feed and nothing merges across them:
  SBB's, DelFi's and NS's "Zürich HB" are three records — two of them even
  share an Onestop ID.

### Quota and crawl cost

Transitland's developer tiers (2026-12-31): **Free** — 10,000 REST queries
and 100,000 tiles per month, no GraphQL; **Professional** — $200/month
pre-paid annually ($250 monthly) — 200,000 REST queries, 1,000,000 tiles,
25,000 GraphQL. The live map already draws from the tile quota; its current
consumption is not known here (Q1).

z12 tiles per bounding box (bbox count; roughly 60–70 % carry land):

| Bounds                                   | z12 tiles | daily / weekly per month |
| ---------------------------------------- | --------- | ------------------------ |
| Switzerland (5.956–10.492 E, 45.818–47.808 N) | 1,802 | 54 k / 7 k          |
| Switzerland + border                     | 2,496     | 75 k / 10 k              |
| Alps (5.5–16.5 E, 43.3–49.0 N)            | 11,970    | 359 k / 48 k             |
| Central Europe (4–20 E, 42–52 N)          | 30,927    | 928 k / 124 k            |

A weekly Alps crawl fits the free tier and leaves about half of it to the
live map; anything daily beyond Switzerland, or a Europe-wide bounds, needs
the Professional tier. The REST API is a separate quota that is unused
today; its `stops` endpoint pages with `after`/`limit` (maximum `limit` not
documented) and whether its stop payload carries the tile's
`route_onestop_ids` / `route_types_basic` could not be verified without a
key.

### Tooling facts established for this design

* No vector-tile library is a dependency; `requests` and `httpx` are. The
  MVT needed here is points with varint tags — a reader of ~150 lines
  covers it (the investigation used one).
* Precedents: tile views created in migrations (`huts_for_tiles`,
  migrations 0053–0056); computed tile-source versions in
  `basemaps/tile_assets.py` (`huts`, `geoplaces` — DB aggregates folded into
  `?v=`); django-q2 schedules are admin rows (`django_q_schedule`; no
  migration registers `martin_asset_watch`); `martin_clean_cache` purges the
  geoplaces function cache; `tests/apps/huts/test_martin_sync_config.py`
  pins the passthrough's key resolution; `scripts/lane-martin.sh` runs a
  lane Martin against the lane database.

## Goals / Non-Goals

**Goals:**

- One feature per station or named stop group in all three style families
  and everywhere in the synced bounds — cross-feed copies and the Swiss
  feed's own naming pairs alike — with the union of the merged records'
  route types, route ids and agencies so mode filters, sort keys and the
  popup's mode list stay right.
- No change for clients: same source id, layer name, properties,
  serialization and `promoteId`; no API version.
- A deploy that is behaviour-neutral until the data is proven, with an
  automatic fallback to today's passthrough and a one-step rollback.
- A merge that is deterministic, reviewable (every cluster is recorded) and
  tunable by data (rules and lists), not by style edits.

**Non-Goals:**

- Merging distinct neighbouring stops ("… Molino Nuovo" and "… Molino Nuovo
  2"), platforms with their station (the z17+ detail band needs them), or
  standalone-stop pairs of one feed (the French regional duplicates).
- Real-time data: the copy refreshes on a schedule; Transitland's own tiles
  lag "up to a few hours" behind its REST API anyway.
- A cross-feed identity model or an upstream contribution to Transitland.
- The style-level foreign-feed drop outside this rollout, and any frontend
  change.

## Decisions

### D1 — Materialize from the z12 tiles, merge offline, serve a table

| Option | Mechanism | Why not / why |
| --- | --- | --- |
| O0 style filters + collision | extend the presence's drop | Not a merge: drops by country and feed, cannot union attributes, misses stop-typed copies, same-feed pairs and everything outside CH. Stays as the interim state and as a possible stopgap for the overlay (D9). |
| O1 Martin post-processing | filter/rewrite the passthrough's tiles | Does not exist: the pipeline converts encodings and bakes terrain rasters only. |
| O2 REST API crawl | `GET /api/v2/rest/stops?bbox&limit&after` | A second, today unused quota with a lower free ceiling (10 k/month); page size and the route attributes of the payload unverified; JSON paging over several hundred thousand records. Fallback if the tile crawl ever proves impractical. |
| **O3 z12 tile crawl** | fetch the z12 tiles of the bounds, decode, merge, store | **Chosen.** Same endpoint and key as the live map; the tiles are verified complete at z12; they carry every property the consumers read; one request covers ≈ 6.6 km × 6.6 km (≈ 1,000 records in a city, 440 in the country). |
| O4 client-side | dedupe in `data` events / `feature-state` | Per-tile view of a cross-tile problem (buffered tiles repeat a record, borders split pairs), no union in expressions, three style families plus the subset, frontend-only effort outside this repo. |
| O5 tile-router filter | decode and filter MVT in njs/Lua per request | Protobuf decoding in the router image, per-request cost, a loser list rather than a merge, a new runtime to operate. |
| O6 `martin cp` archive | copy the passthrough to MBTiles, post-process | The same decoder and merge code, plus re-tiling z11/z13/z14 from z12 by hand; no advantage over a table Martin tiles on the fly. |
| O7 Transitland Datasets | bulk stop files | A manual download product (free for non-commercial use, commercial by negotiation), no schedule, no route attributes confirmed. |

O3 costs 2–2.5 days (D2–D8) against the ~1 day this lane allowed for an
implementation, and it makes the live map's tile quota fund a background
crawl — hence a proposal, not code.

### D2 — Rows, a run record and a lean tile view

New app `server/apps/transit` (source data, not map-catalog configuration —
`basemaps` stays the style side):

* `TransitlandSyncRun`: `status` (`running` / `complete` / `failed`),
  `started_at`, `finished_at`, `bounds`, `zoom`, counters (`tiles_total`,
  `tiles_empty`, `tiles_failed`, `records`, `stations`, `clusters`,
  `absorbed`), `error`, `is_current` (partial unique index: at most one
  current run). A run's rows are written under its own id and become
  visible only when it is marked current, in one transaction — a crashed or
  rate-limited crawl never shows. The previous current run is kept until
  the next one publishes, then deleted with its rows.
* `TransitlandStop`: identity `bigint` primary key (the MVT `id` is
  unstable and `onestop_id` is not unique), `run` FK (PROTECT), `onestop_id`
  (indexed, not unique), `feed_onestop_id`, `feed_version_sha1`, `stop_id`,
  `stop_name`, `location_type` smallint (0/1), `parent` self-FK nullable
  (a platform's station), `location` `Point(4326)` with a GiST index,
  `route_types_basic` `smallint[]`, `route_types` `int[]`,
  `route_onestop_ids` `text[]` (sorted, distinct), `agencies` /
  `agency_onestop_ids` `jsonb`, `operator_name`, `operator_short_name`,
  `operator_onestop_id`, `adm0_name`, `adm0_iso`, `adm1_name`, `adm1_iso`,
  `merged_from` `jsonb` (`[{onestop_id, feed_onestop_id, stop_name}]`, empty
  for an unmerged record), `TimeStampedModel`.
* The tile view `transitland_stops_for_tiles` (migration-created like
  `huts_for_tiles`) selects the current run and projects Transitland's names
  and serialization: `onestop_id`, `stop_name`, `location_type`,
  `parent_station` (the parent's `onestop_id`, NULL when there is none —
  the styles test `has`), `route_types_basic` and `route_onestop_ids` as
  `array_to_json(...)::text` (`"[0, 3]"` — the MVT spelling the style
  needles and the popup's JSON parse accept), `feed_onestop_id`,
  `adm0_iso`, `adm0_name`, `adm1_iso`, `adm1_name`, `operator_name`,
  `location`. `routes`, the `parent_station` blob and `agencies` are not
  served — nobody reads them and they are ~85 % of Transitland's bytes, so
  the served tiles get several times lighter.
* Martin source (generated by `martin_sync`): the `transitland_stops` table
  source over the view — `geometry_column: location`, `srid: 4326`,
  `geometry_type: POINT`, typed `properties` like the huts source, `extent:
  4096`, `buffer: 16`, `clip_geom: true`, `minzoom: 11`, `maxzoom: 14`,
  the passthrough's `cache_control`, `convert_to_mlt: auto` and
  `attribution`. No `id_column` (same as the huts: clients key by the
  promoted `onestop_id`).

### D3 — The merge rules

Pure functions over plain records (`merge.py`), no I/O, every threshold and
list a module constant.

* **Scope.** Candidates are stations (`location_type` 1) and standalone
  stops (0 without a parent); a pair needs a station on at least one side.
  Platforms are never candidates (D5). Radius 150 m (haversine).
* **Rule A — same name.** Names are normalized — NFKD, combining marks
  stripped (é → e, ü → u), case-folded, every non-alphanumeric run to one
  space — and two names match when their normal forms are equal or become
  equal under the German transliteration (`ue` → `u`, `oe` → `o`, `ae` →
  `a`): "Zuerich HB" = "Zürich HB", "ZUERICH HB" = "Zürich HB",
  "Zürich, Binz" = "Zürich Binz". Numbers stay significant ("… Molino
  Nuovo 2" ≠ "… Molino Nuovo").
* **Rule B — same name minus a station qualifier.** Equal after dropping
  the generic tokens `bahnhof`, `bahnhofplatz`, `hauptbahnhof`, `hbf`, `hb`,
  `bf`, `bhf`, `gare`, `stazione`, `station` (both sides, remainder
  non-empty): "Bern, Bahnhof" → "Bern", "Basel, Bahnhof SBB" → "Basel SBB",
  "Zürich Stadelhofen, Bahnhof" → "Zürich Stadelhofen". This is what folds
  the tram/bus hub named after its station into it. It is a taste call
  (Q4): the hub's platforms stay separate records (D5), only the group
  collapses.
* **Rule C — a foreign feed's rail copy.** Different feeds, both carrying
  route type 2, at most 30 m apart, names irrelevant: "Genève Cornavin" is
  "Genève" (1.8 m), "Bâle Saint-Jean" is "Basel St. Johann" (16.1 m),
  "St. Gallen(CH)" is "St. Gallen" (0.0 m). Two heavy-rail stations of
  different feeds 30 m apart are the same station; 30 m keeps "Lugano FLP"
  (67–122 m from the nearest "Lugano" record, a separate railway) out of
  "Lugano".
* **Clustering.** Matched pairs are joined transitively (union-find); the
  cluster's winner (D4) is its anchor and any member farther than 150 m
  from the anchor splits off again — the chain Lancy-Pont-Rouge (SBB) ←
  SNCF copy → "Lancy-Pont-Rouge, gare" would otherwise pull the bus hub 241
  m away into the rail station.
* **Measured effect** (the 63-tile sample): A links 55 pairs, B 45, C 4;
  39 clusters absorb 69 records; every cross-feed copy in the inventory
  above is absorbed, including all five Zürich HB copies; nothing in the
  326 unlinked pairs is merged. Known residuals, left to collision as
  today: differently named hubs ("Basel, Badischer Bahnhof" is Basel Bad
  Bf's bus hub, 96 m), long-distance bus stops ("Chur train station", 23 m,
  a standalone stop), the French regional feed's own pairs.

### D4 — The winner and what it carries

Ordered, deterministic: (1) the most defining mode — the lowest rank in
`seed_lib.TRANSPORT_MODES` order (rail, tram, metro, …, bus), so the icon,
the presence band and the colour never change through a merge; (2) the most
routes; (3) a station over a stop; (4) the home feed for `adm0_iso`
(`f-u0-switzerland` for CH; none elsewhere yet); (5) the spelling with
non-ASCII letters ("Zürich HB" over "Zuerich HB"); (6) the name, then the
id, lexicographic. "Most routes" alone fails on the hubs: "Bern, Bahnhof"
has 69 routes against "Bern"'s 52 and would rename the main station.

The winner keeps `onestop_id`, name, position, feed, operator and
`location_type`; it receives the union of `route_types_basic`,
`route_types`, `route_onestop_ids` and the agencies (sorted, distinct) —
so a merged "Zürich HB" still reads as rail, a merged "Zürich Binz" (bus +
rail) as rail, and the route-count proxy only grows. `merged_from` records
every absorbed record with its feed and name; the cluster is in the run
report and filterable in the admin.

### D5 — Platforms follow their station

A record's children (platforms whose `parent_station` names it) are
re-parented to the winner: their `parent_station` property stays non-NULL,
so they keep hiding behind the station below z17 and showing as boarding
positions in the detail band. Nothing else moves.

### D6 — The sync job

`app transitland_sync`: enumerate the z12 tiles of `TRANSITLAND_SYNC_BOUNDS`
(a list of bounding boxes; default the Alps box 5.5–16.5 E, 43.3–49.0 N,
11,970 tiles), fetch them concurrently (`TRANSITLAND_SYNC_CONCURRENCY`, 4;
timeout 30 s; three retries with back-off on 5xx), decode and collect the
records under a new run. Progress is kept per tile (`TransitlandSyncTile`:
run, z, x, y, status, feature count) so `--resume` continues an interrupted
crawl without refetching. A 429 aborts the run (`failed`, "rate limited"),
a 401/403 too (key); a partial crawl is never published. Then the merge
runs, the run's rows are bulk-written, platforms re-parented, and the run is
marked current in one transaction. `--dry-run` crawls and reports without
writing, `--bounds` overrides the setting, `--fixture` loads records from a
JSON file instead of crawling (lanes and tests have no key). The report
(counters, the full cluster list with the linking rule and distance) goes to
stdout and, with `--report`, to a file. Cadence comes from a django-q2
schedule row — weekly on the free tier, daily on Professional (Q3); the
crawl runs 15–40 minutes, far inside the cluster's 24 h timeout.

### D7 — Serving switch with automatic fallback

`martin_sync` keeps generating the passthrough exactly as today **unless a
current run exists**; then the `transitland_stops` entry becomes the table
source of D2 (the passthrough entry goes — one id, one source) and the
command logs the switch. Consequences: deploying PR A and PR B changes
nothing until `transitland_sync` has succeeded once on the environment; a
lane without a key serves what it serves today; a failed run leaves the
previous current run and therefore the table in place (stale beats empty —
the fallback to the passthrough applies only when there is no run at all).
Rollback: redeploy the previous image, or flip `is_current` off and run
`martin_sync` + restart Martin. The deploy order is migrate →
`transitland_sync` (manual, once) → `martin_sync` (the deploy job already
runs it) → Martin restart.

### D8 — Cache rotation

The `transitland_stops` source joins the computed tile-source versions of
`tile_assets` (`huts` and `geoplaces` are registered there): its `?v=` folds
the current run's id and `finished_at`, so every published sync rotates the
tile URLs in the served styles and the 4-day edge cache starts cold — no
purge needed; the Bunny purge tag `tiles:transitland_stops` remains for
manual purges. Martin's in-memory cache of table tiles is per process and
dies with the restart.

### D9 — The styles after the switch

Nothing in the styles changes with the switch (same source id, layer,
properties). Two follow-ups: remove `_transport_presence_not_a_foreign_twin`
from the three station filters once a sync report on staging shows every CH
cross-feed pair absorbed (a `STYLE_COMPOSITION_REVISION` bump and
`map_seed`; the 13 station-typed copies of the sample are all absorbed by
A/C), and — until the
pipeline ships — optionally extend the same drop to the interactive
overlay's layers as a stopgap if the overlay's z15+ duplicates matter
before (a few lines in `transport_style`, out of scope here). The
sort-key collision rule stays: distinct neighbouring stops still rely on
it.

### D10 — Coverage is a decision, not a detail

The passthrough serves stops worldwide; a crawled copy serves the bounds.
Wodore's content is Alpine, but its huts are not only European (the huts
source lists New Zealand), and a map without any transit outside the bounds
is a visible change. Three ways: accept the bounds as the product's transit
coverage (recommended first step; the bounds are one setting and can grow),
buy the Professional tier and crawl wider (Central Europe's ~31 k tiles
are daily at that tier's limit; the whole continent to Lisbon and Helsinki
is ~420 k in the bounding box and exceeds even the Professional tile tier
at a weekly cadence), or keep a second, passthrough-fed copy of the layer
families for the rest of the world (rejected: doubles the transport layers,
the twins manifest and the frontend's claims). Q2.

## Risks / Trade-offs

- **Quota.** A crawl draws from the same monthly tile budget as the live
  map. The 429 guard protects the live map (a crawl stops; the previous
  data keeps serving), and the cadence is chosen against the tier (Q1, Q3).
- **Coverage regression** outside the bounds (D10) until the bounds grow.
- **Staleness** up to a week on the free tier, against Transitland's daily
  rebuild — the passthrough already caches four days.
- **False merges.** Rule B folds a hub into its station by name; a stop
  named like a nearby station minus a qualifier would join it. The sample
  shows none, the qualifier list is data, every cluster is reported, and a
  re-run with adjusted rules repairs the copy within one crawl. False
  splits (differently named copies) remain — collision hides those that
  overlap, as today.
- **Winner flips** between runs when route counts cross over would change a
  station's served `onestop_id`; the mode rank first makes that rare (the
  home rail record stays the winner of its cluster), and nothing persists
  the id.
- **Schema drift** at Transitland: the sync maps known attributes and
  ignores unknown ones; a renamed attribute surfaces as a failed
  completeness check (`location_type`, `onestop_id`, `stop_name`, a
  geometry are required per record).
- **Licence.** The merged copy is a derived dataset of feeds with mixed
  licences; the passthrough redistributes the same records today, but
  merging and storing may be treated differently — to confirm before PR B
  (Q5). Transitland's REST API exposes per-feed licence flags
  (`license_create_derived_product`, `license_redistribution_allowed`) that
  a feed allow-list could enforce.
- **Low-zoom weight.** A table source tiles every record at every zoom; the
  passthrough's z11 tiles are sampled. Stations plus standalone stops are a
  quarter of the records, so if z11–z13 tiles turn out heavier than the
  passthrough's, a function source can emit platforms only from z14 (Q6).
- **One more scheduled job** with an external dependency: failures reach
  Sentry through the q2 error reporter, and a failed run never degrades the
  map below "last successful copy".

## Migration Plan

1. **PR A — data.** The `transit` app, migrations (tables, view), the MVT
   reader, `merge.py` with the recorded sample as fixtures, the command,
   `martin_sync` untouched. Run `transitland_sync --dry-run` and then a real
   run on staging; review the cluster report; measure tiles and the crawl.
   Revertible by unmigrating (no consumer yet).
2. **PR B — serving.** The `martin_sync` switch with its guard and tests,
   the tile-source version registration, the schedule row on staging and
   production, AGENTS.md (deploy order, bounds, cadence, rollback).
   Behaviour-neutral until the first run exists.
3. **PR C — cleanup.** Retire the presence's foreign-feed drop,
   `STYLE_COMPOSITION_REVISION`, `map_seed`; update the transport overlay
   tests.

## Open Questions

- **Q1 — Tier and usage.** Which Transitland plan do staging and production
  use, and how many tiles does the live map fetch per month? A weekly Alps
  crawl needs ~48 k of the free 100 k.
- **Q2 — Coverage.** Is transit outside the Alps bounds wanted (D10)? If
  so, Professional tier + wider bounds, or a second source?
- **Q3 — Cadence.** Weekly (free tier) or daily (Professional)?
- **Q4 — Taste.** Rule B (a hub joins the station it is named after), rule
  C's 30 m name-agnostic cross-feed merge, the qualifier list, 150 m.
- **Q5 — Licence.** Does storing a merged copy need Transitland's or the
  feeds' consent, or a feed allow-list by licence flag?
- **Q6 — Low zooms.** Table source only, or a function source that withholds
  platforms below z14?
- **Q7 — Interim.** Extend the presence's foreign-feed drop to the
  interactive overlay now, or wait for the pipeline?
