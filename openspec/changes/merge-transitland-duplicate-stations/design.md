# Design: merge-transitland-duplicate-stations

## Context

Everything below was read in code in this lane (`main` at `41a9d94d74`, PR
#632) and — where marked *measured* — probed against the staging
passthrough, `https://tiles.stg.wodore.com/transitland_stops/{z}/{x}/{y}`, on
2026-12-31 (schema, completeness, duplicate inventory) and on 2027-01-01
(buffer, borders, timings), with a dependency-free MVT reader and writer
(this machine holds no Transitland key; the staging tile server injects it).
Deployment facts are from `burginfra` at `4f2dd6d`, frontend facts from
`wodore-frontend-quasar` at `origin/main` (`d4bb06bb7`), Interline's Terms
of Service (`interline.io/legal/terms`) and `transit.land/terms` were read on
2027-01-01. Martin's capabilities are from `maplibre.org/martin`
(postprocessing, passthrough).

### The source today

* `tile_server/config/martin.yaml` → `martin_sync/config/martin.yaml`
  (`app martin_sync`) defines `passthrough.sources.transitland_stops`:
  `https://transit.land/api/v2/tiles/stops/tiles/{z}/{x}/{y}.pbf`, the
  `apikey` header resolved from the `TRANSITLAND_API_KEY` setting (#635),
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
  foreign-feed drop), `onestop_id` (identity). All three source definitions
  use the `.mlt` URL space with `encoding: mlt`.
* The presence is part of every composed basemap (`compose_basemap_style`),
  so every map session at z11+ fetches this source, overlay or not.
* The frontend reads four properties (`WdTransportPopup.vue`,
  `selection/entries/transport/modes.ts`, `selection-store.ts`):
  `stop_name`, `onestop_id`, `operator_name` and `route_types_basic`
  (parsed as a JSON array). Nothing persists an `onestop_id`.
* The presence drops foreign-feed records inside Switzerland
  (`_transport_presence_not_a_foreign_twin`: `adm0_iso = CH` and
  `feed_onestop_id ≠ f-u0-switzerland`) in its three STATION bands; the
  stops band, the whole interactive overlay and everything outside
  Switzerland are uncovered.
* Serving chain in staging and production: client → Bunny (staging) → the
  martin nginx-cache tier (a 12 GiB disk cache with `serve-stale`, burginfra
  `nginx-cache-config.conf`) → Martin (memory cache, per process) →
  Transitland. A watcher sidecar restarts Martin whenever `martin_sync`
  touches a file, so the memory cache lives per deploy. The backend runs
  gunicorn sync workers — production 1 replica × 3 workers, `--timeout 30`.

### What a tile carries (*measured*)

* 20 attributes — the public docs list 13: `stop_id`, `stop_name`,
  `location_type`, `onestop_id`, `feed_onestop_id`, `feed_version_sha1`,
  `parent_station`, `adm0_name`, `adm0_iso`, `adm1_name`, `adm1_iso`,
  `agencies`, `agency_onestop_ids`, `route_onestop_ids`, `route_types`,
  `route_types_basic`, `routes`, `operator_name`, `operator_short_name`,
  `operator_onestop_id`. The MVT feature `id` is Transitland's internal,
  explicitly unstable id (it changes with the daily rebuild). **Every
  attribute is a string except `location_type`, a boolean** — a writer for
  the tiles needs string and bool values only.
* `location_type` is `true` for a station, `false` for a stop/platform; only
  0 and 1 occur in the sample.
* `parent_station` is a JSON string of a reduced parent record (`id`,
  `onestop_id`, `stop_id`, `stop_name` …); `routes` a JSON string of every
  route object. Neither is read by any consumer. Attribute bytes over an
  80-tile mixed block (3,517 candidates): `routes` 67.4 %, `parent_station`
  10.5 %, `agencies` 6.9 %, everything else below 2.1 % each. A z12 urban
  tile weighs 1.6–1.9 MB uncompressed (Bern 1.72, Genève 1.91, Zürich 1.62;
  a rural one 0.47); a z14 city tile is 1.36 MB as MVT and 0.47 MB as MLT.
* **z12 is complete, z11 is sampled.** For four z12 tiles (Zürich, Bern,
  Genève, Zug area) the union of the 16 z14 children contained no station
  missing from the parent (238/230, 254/246, 269/264, 140/133 stations —
  the parent has a few buffered extras). A z11 tile carries 39 % of the
  stations of its four z12 children.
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
least one side; the rules in D5 link 104 of them into **39 clusters that
absorb 69 of the 1,272 candidate records** (sizes 2 × 23, 3 × 9, 4 × 1,
5 × 5, 6 × 1); the other 326 stay unlinked — distinct neighbouring stops
("Lugano, Piazza Molino Nuovo" and "… Nuovo 2" 81 m apart, "Paradiso,
Stazione/Scuole" next to "Paradiso, Stazione") and a few copies that only
a name rule cannot catch ("Basel, Badischer Bahnhof", the bus hub of Basel
Bad Bf, 96 m). Distances of the linked pairs: the cross-feed copies lie
within 57 m of their home record, the same-feed hub pairs reach 127 m.

### Why nothing merges at serve time — and what can

* **Martin.** A passthrough proxies tiles from an upstream HTTP tile
  server: Martin fetches each tile and serves the bytes. The post-processing
  pipeline has exactly four steps — `convert_to_mlt`, `convert_to_mvt`,
  `convert_to_hillshade`, `convert_to_contours`; none filters or rewrites
  features, and a function source can only run SQL against our database.
  But a passthrough takes **any** HTTP tile server as its upstream, and
  converts MVT to MLT whatever that upstream is.
* **MapLibre.** Expressions evaluate one feature at a time; the only
  cross-feature mechanisms are collision (which the styles already use:
  `symbol-sort-key` prefers stations and, in the presence, the route-richest
  record) and `feature-state` written by client code. Neither unions
  attributes, and the Leaflet subset has no feature-state.
* **Transitland.** Records are per feed and nothing merges across them:
  SBB's, DelFi's and NS's "Zürich HB" are three records — two of them even
  share an Onestop ID.
* **What can: a proxy that owns the bytes for a moment.** A small service
  that fetches the tile, decodes it, merges and re-encodes it. z12 tiles
  are complete and carry every property the consumers read, so one z12 tile
  is enough input for all 21 tiles of its family (z12, four z13, sixteen
  z14) — and z12 tiles are 1/16 of the z14 request count.

### Quota and tiers (Phase 2 inputs, not Phase 1's)

Transitland's developer tiers (2026-12-31): **Free** — 10,000 REST queries
and 100,000 tiles per month, no GraphQL; **Professional** — $200/month
pre-paid annually ($250 monthly) — 200,000 REST queries, 1,000,000 tiles,
25,000 GraphQL. The live map already draws from the tile quota; its current
consumption is not known here.

z12 tiles per bounding box (bbox count; roughly 60–70 % carry land):

| Bounds                                   | z12 tiles | daily / weekly per month |
| ---------------------------------------- | --------- | ------------------------ |
| Switzerland (5.956–10.492 E, 45.818–47.808 N) | 1,802 | 54 k / 7 k          |
| Switzerland + border                     | 2,496     | 75 k / 10 k              |
| Alps (5.5–16.5 E, 43.3–49.0 N)            | 11,970    | 359 k / 48 k             |
| Central Europe (4–20 E, 42–52 N)          | 30,927    | 928 k / 124 k            |

Phase 1 adds no scheduled consumer of this quota (D6); the table matters
when Phase 2's refresh is designed.

### Owner direction

> "Keep it simple now; later I need transit as geoplaces anyway."

Phase 1 is therefore the smallest thing that merges on the live map, and
Phase 2 the end state. The merge rules and the recorded fixtures are shared.

### New measurements for the proxy (*measured 2027-01-01*)

Staging passthrough, pure-Python codec on CPython 3.14, this machine.

* **Tile geometry.** A z12 tile is 6.6–6.8 km across in Switzerland
  (1.62–1.66 m per px of 4096). **The upstream buffer is 80 px**: every
  probed tile carries features up to 80 px (≈ 130 m) outside its extent —
  the same on both axes in six city tiles, less elsewhere only because
  nothing stands there. The upstream z11 tile is the sampled one (39 %).
* **A border splits pairs that are close together.** Merging each z12 tile
  on its own (the "within the requested tile" rule) and comparing every
  candidate feature that two adjacent tiles both serve: **4 of 32 edge
  pairs around eight city tiles disagree** (Zürich, Bern, Basel, Genève,
  Lugano, St. Gallen, Zug, Luzern). All four are a hub and the rail station
  it is named after, 49–96 m apart, one record in the one tile's buffer
  zone and the other just beyond it:
  "Zürich Wiedikon, Bahnhof" ↔ "Zürich Wiedikon" (51.9 m, west edge of
  2145/1434), "Zollikon, Bahnhof" ↔ "Zollikon" (48.6 m, south edge of the
  same tile), "Worblaufen, Bahnhofplatz" ↔ "Worblaufen" (96.1 m, north edge
  of Bern 2132/1441), "Baar, Bahnhof" ↔ "Baar" (50.8 m, east edge of Zug
  2144/1437). In each, the tile that holds both records merges them and the
  other still serves the hub on its own — the duplicate is back as soon as
  a viewport spans that border. Distance alone does not protect: 52 m
  straddles as soon as the border runs between the two records.
* **The 3×3 neighbourhood removes it.** The same comparison with each
  tile's clusters computed over its own and its eight neighbours' features:
  **0 of 32 pairs disagree** (848 shared features). A conditional halo (a
  neighbour only where a served candidate lies in the buffer zone or within
  ≈ 12 px inside the edge) also measured 0 of 32 — but it fired on 29 of
  the 32 sides (55 of 64 neighbour tiles) and on 70 of 80 tiles of a mixed
  urban/rural block (127 sides), and its correctness for chains of three
  or more records around tile corners depends on the buffer geometry. D4
  takes the unconditional 3×3.
* **Timings.** Fetching a z12 tile through the staging passthrough takes
  0.28–1.36 s (0.29–2.9 MiB). Decoding one takes 7–41 ms (244–1,213
  features). Finding the candidate pairs is 3–35 ms naïvely (every pair) and
  at most 1 ms on a 150 m grid; the clustering takes 1–4 ms per tile and
  13–92 ms over a 3×3 union (the prototype re-parses JSON attributes per
  comparison). Encoding the merged tile takes 42–88 ms.
* **Sizes.** The merged, lean z12 tile of a city (every attribute but
  `routes`; 965–1,199 features after the merge) is 247–281 KiB as MVT and
  49–54 KiB gzipped; a z14 child of it (≈ 70–76 features) 19–30 KiB as MVT
  and 5–7 KiB gzipped — against 0.47 MiB MLT for today's z14 city tile.
* **Deriving a z14 tile from the merged parent** takes 19 ms when the
  cached row holds the pickled records and 52–70 ms when it holds MVT bytes
  (the decode dominates).

### Legal facts (Interline ToS of 2025-05-09; transit.land/terms)

Read on 2027-01-01. The terms page's list was "last updated on May 9,
2025" and defers to "Interline's standard Terms of Service".

* **Attribution.** "Attribution must include the name 'Transitland' and/or
  the Transitland logo. Attribution must also include a link to this webpage
  … `https://www.transit.land/terms` … clearly visible to end-users of a
  website, a webmap …". Today's catalog attribution (`map_seed.py`, the
  source row and the `transport-stops` legend link) points at
  `https://www.transit.land` — the homepage, not the terms page.
* **Feed licences.** "It is the responsibility of each Transitland data and
  API consumer to confirm any license requirements imposed by the source
  feeds and to meet those requirements." The ToS (§2 Third Party Data and
  Services) repeats it for GTFS feeds and names the ODbL share-alike case.
  The terms page lists a per-feed attribution text for some feeds (e.g.
  "Clearly acknowledge MassDOT as the provider of the Data") — none for the
  Swiss feeds in the extracted page, but the list is "dynamically generated"
  and the extraction may be incomplete; the audit in D10 settles it.
* **End-user terms.** ToS §2 End User License Agreement: "For your products
  and service, you must have users accept an enforceable an end-user license
  agreement that includes a disclaimer of all liability of Interline (or
  generally, your 'licensors')." §4 disclaims every warranty ("as is",
  correctness/completeness not guaranteed) and limits the liability of
  "Interline nor any of its … licensors or suppliers".
* **No standalone redistribution.** ToS §2 Limitations: the Content may not
  be made "available to any third party on a standalone basis or in a
  competitive service"; the licence is to "integrate the Content into your
  apps … and create and distribute maps … for use by your end users". Tiles
  of the map qualify; a stops API would not.
* **Wodore today**: the frontend (`wodore-frontend-quasar`, `origin/main`)
  ships a data policy (`/data-policy`) and no terms of use; the backend has
  no terms template or app. The gaps predate this change — the passthrough
  has served Transitland data since #452.

### Tooling facts established for this design

* No vector-tile library is a dependency; `requests` and `httpx` are. The
  MVT needed here is points with string/bool tags — a reader of ~150 lines
  and a writer of ~80 cover both (the investigation wrote both).
* Precedents: a DB tile cache created by a migration with an unmanaged
  model (`availability_tile_cache`, migration `0016`, `cache_ttl`); computed
  tile-source versions in `basemaps/tile_assets.py` (`VERSIONED_TILE_SOURCES`
  — a `revision` entry folds a code revision into `?v=`); plain public views
  next to the API (`assets/logo/<name>`, `robots.txt`, `llms.txt` in
  `server/urls.py`); `tests/apps/huts/test_martin_sync_config.py` pins the
  passthrough's generated config; `scripts/lane-martin.sh` runs a lane
  Martin against the lane database.
* `tile_assets._tile_source_version` versions tile URLs **on the tile origin
  only** (`{{env:MARTIN_TILE_URL}}`, root-relative, or an absolute URL on
  that origin); a tile URL on another host gets no `?v=` without extending
  it.

## Goals / Non-Goals

**Goals:**

- One feature per station or named stop group in all three style families
  and everywhere Transitland covers — cross-feed copies and the Swiss
  feed's own naming pairs alike — with the union of the merged records'
  route types, route ids and agencies, so mode filters, sort keys and the
  popup's mode list stay right.
- No change for clients: same source id, URLs, encoding, layer name,
  properties, serialization and `promoteId`; no API version, no frontend
  change.
- Small enough to delete: no stop rows, no crawl, no schedule; a setting
  flips the proxy in and out, with an automatic fallback to today's bytes.
- A merge that is deterministic, reviewable (an audit prints every cluster
  and checks every tile border) and tunable by data (rules and lists), not
  by style edits.
- The legal footing Interline's terms require before the layer goes live.

**Non-Goals:**

- Merging distinct neighbouring stops ("… Molino Nuovo" and "… Molino
  Nuovo 2"), platforms with their station (the z17+ detail band needs them),
  or standalone-stop pairs of one feed (the French regional duplicates).
- Real-time data: tiles are cached for days; Transitland's own tiles lag
  "up to a few hours" behind its REST API anyway.
- A cross-feed identity model or an upstream contribution to Transitland.
- Transit as geoplaces (Phase 2, D11) and any frontend change.

## Decisions

### D1 — Proxy now, geoplaces later, materialization never twice

| Option | Mechanism | Why / why not |
| --- | --- | --- |
| **P — on-the-fly proxy (Phase 1)** | a Django view between Martin's passthrough and Transitland: fetch the z12 parent + neighbours, decode, merge, resample, cache per tile | **Chosen for now.** ≤ 1 day; no stop rows, no crawl, no schedule, no quota decision; invisible to clients (Martin keeps converting to MLT); a setting switches it on and off with today's behaviour as the fallback. Rules, codec and fixtures carry over to Phase 2. Costs: a per-tile cache table, the merge runs per viewed tile, positions come from the z12 grid. |
| M — materialized copy + refresh | a `transit` app, `TransitlandStop` rows from a z12 crawl, a lean view served by Martin as a table source | The right shape **once transit is a first-class dataset** — which is Phase 2 (geoplaces), not a separate stop table. As a standalone step it would be built and then thrown away: 2–2.5 days, a new scheduled consumer of the tile quota (the tier and cadence decisions, Q1/Q3 of the first version), a coverage decision (the passthrough is worldwide), a publish guard and a rollback order. |
| S — style filters + collision (status quo) | extend the presence's foreign-feed drop | Not a merge: drops by country and feed, cannot union attributes, misses stop-typed copies, same-feed pairs and everything outside CH. Stays only until P is live; then the drop retires (D9). |
| client-side | dedupe in `data` events / `feature-state` | Per-tile view of a cross-tile problem (see D4), no union in expressions, three style families plus the subset, frontend-only effort outside this repo. |

(The REST crawl, `martin cp` archive and Transitland Datasets variants of the
first version remain what they were — materializations, covered by M.)

### D2 — The merge lives in a Django view; the proxy is the passthrough's upstream

**Where the code runs.** Two candidates: a Django view, or "a second
upstream in the tile-router".

| Candidate | Verdict | Why |
| --- | --- | --- |
| **Django view** | **chosen** | The merge is ~400 lines of Python over a ~230-line codec; it runs under pytest and pyrefly like everything else, reads the key from the settings (#635), reports to Sentry, and uses the project's DB-cache precedent. Nothing new to operate. |
| tile-router (`nginx:1.27-alpine`) | rejected | The stock image has no scripting module; nginx cannot decode protobuf, compare names or union JSON lists. It would need njs or Lua — a new runtime in the router image, a protobuf decoder written in JavaScript, the same module in burginfra's nginx-cache tier (the edge the clients actually hit), no test harness, no settings access for the key — for code Phase 2 deletes. (The first version rejected the same idea as O5.) |

**How the client reaches it.** The view could be a second tile origin the
styles point at, or the upstream of Martin's existing passthrough. The
latter is chosen: `martin_sync` renders `transitland_stops` with
`url: ${TRANSITLAND_PROXY_UPSTREAM}/transitland_stops/{z}/{x}/{y}.pbf` and
without the `apikey` header when the setting is set.

| Wiring | Behind Martin (chosen) | Second tile origin |
| --- | --- | --- |
| Style documents | unchanged — `.mlt` + `encoding: mlt` stay; Martin converts the proxy's MVT as it converts Transitland's | three sources re-pointed, `encoding` dropped, `STYLE_COMPOSITION_REVISION` + `map_seed` |
| `?v=` rotation | works as is: the URLs stay on the tile origin, `VERSIONED_TILE_SOURCES` applies | `tile_assets` versions tile-origin URLs only — an extension for a second origin |
| Serving path | unchanged: Bunny → nginx-cache tier (12 GiB disk, serve-stale) → Martin memory → proxy. The proxy is hit once per tile per deploy at most; a proxy outage leaves the edge serving stale tiles | Bunny in staging; production's `hub` host is served direct (no CDN, burginfra's `CDN_SUBDOMAIN` is empty there) → Django. Every map session's transit tiles (the presence is in every basemap) land on 3 sync gunicorn workers |
| Purge tags, CORS, cache headers | unchanged (`tiles tiles:transitland_stops`, the passthrough's `Cache-Control`) | emitted by the view; another Bunny zone |
| Environment plumbing | one internal URL per environment where Martin runs (k8s: the backend service — a burginfra value; dev stack and lane: `host.docker.internal`) | one public URL per environment (seedable as an `EnvVar` row) |
| MLT | kept | MVT only (no Python MLT encoder; Martin cannot transcode an uploaded body) |

Keeping the tiles host means burginfra gets one value and no nginx change;
the dev stack needs `extra_hosts: host.docker.internal:host-gateway` on the
martin service and the lane script the same flag. The proxy's own URL is an
origin-internal address: it answers `Cache-Control: no-store`, so no CDN
ever caches a second URL space of these tiles.

### D3 — The request path

`GET /tiles/transitland_stops/{z}/{x}/{y}.pbf`, z11–14; anything else is
404. A plain view (`server/urls.py`, next to the other public non-API
views), no query parameters, no JSON, no feature lookup.

1. **Parent zoom.** A z12–z14 request maps to its z12 parent; a z11 request
   to the z11 tile itself (the upstream's sampled zoom — what the styles'
   z11 band was designed around; deriving z11 from four z12 children would
   change its density).
2. **Merged row.** The parent's merged row (D6) is loaded: fresh → used;
   expired → the stale row serves everyone while one request refreshes it
   (a lock in Django's cache framework); missing → built.
3. **Building** (once per parent per TTL): the nine raw rows of the 3×3
   neighbourhood at the parent zoom — from the cache, else fetched from
   Transitland concurrently (`apikey` from the setting, timeout D8) and
   stored — are decoded and united by Transitland's feature id; the merge
   (D5) runs over the union; the parent's own features (the upstream tile
   is exactly the extent plus 80 px buffer) are kept: winners with their
   union, unmerged candidates, platforms as they are; absorbed records are
   dropped. The result is the merged row.
4. **Resampling.** A z12 request is the merged row re-encoded. A z13/z14
   request keeps the features whose child-tile coordinates lie within
   `[−80, 4176]` px (the upstream's buffer, so labels and icons near tile
   edges behave as today): `child_px = (parent_px − offset · 1024) · 2^(z−12)`.
   The child tile is not cached in the DB — Martin's memory and the
   nginx-cache tier cache it; deriving it costs 19–70 ms (measured).
5. **Response.** `application/x-protobuf`, `Cache-Control: no-store`, and a
   diagnostic `X-Wodore-Transit: merged | stale | passthrough` header.

A tile without any candidate skips the neighbourhood: its merged row is its
own raw tile. Positions come from the parent grid — a 1.6 m lattice at z12
in Switzerland (± 0.8 m): station and hub icons never visibly move, the
z17+ boarding positions land on that lattice (Q3).

### D4 — The merge is computed over the 3×3 neighbourhood

The tasking's sketch — "apply the merge rule within the z12 parent tile; all
known duplicates are ≤ 60 m apart → same z12 tile" — does not hold at tile
borders. Measured (Context): the upstream buffer is 80 px ≈ 130 m, so a z12
tile also carries the records up to 130 m outside its extent, and a hub in
that buffer zone whose station stands 20 m further out is served by this
tile without its partner. Four of 32 neighbour pairs around eight cities
disagree that way, with pairs as close as 49 m.

* **Rule.** Clusters are computed over the union of the tile's own features
  and those of its eight neighbours, then the tile serves only its own
  features. Every tile that serves a record sees the same cluster, because
  the union reaches 4096 + 80 px beyond the extent in every direction —
  far beyond any cluster (members lie within 150 m of the winner, chains
  of three within ~450 m ≈ 280 px). Measured: 0 of 32 pairs disagree.
* **Why unconditional.** The conditional halo (fetch a neighbour only when a
  served candidate lies in the buffer zone or within ≈ 12 px inside the
  edge, corners included) also measured 0 of 32, but it fires on 29 of 32
  sides around cities and 70 of 80 mixed tiles, so it saves little where
  tiles are expensive, and its completeness for chains that turn a corner
  depends on the buffer geometry. The unconditional union is simpler to
  state, to test and to trust; the raw rows are shared, so the nine tiles
  cost nine cache reads, and nine upstream fetches only the first time an
  area is viewed in a TTL.
* **Failure mode, if it ever recurs.** A record merged in one tile and not
  in its neighbour reappears as a duplicate exactly when a viewport spans
  that z12 border — collision-culled below ≈ z15, two icons and two chooser
  entries above. The four known cases are listed in the Context; all four
  are fixed by the neighbourhood and pinned as fixtures.
* **Detection.** (1) `app transitland_merge_audit --tile 12/x/y --ring 1`
  builds a tile and its neighbours in-process and compares every feature
  both serve — winner and properties must be identical; it prints the
  disagreements (expected none) and the clusters with their linking rule and
  distance. (2) Every merged row stores its counters and the list of
  upstream tiles it was built from (`meta`), and the proxy logs one line
  per built tile: features, candidates, clusters, absorbed, split-off,
  upstream fetches, durations. (3) A benchmark run on staging after the
  switch compares frames of Zürich Wiedikon, Zollikon, Worblaufen and Baar
  across their borders.

### D5 — The merge rules

Pure functions over plain records (`merge.py`), no I/O; every threshold and
list a module constant; `TRANSITLAND_MERGE_REVISION` bumps with any change
to them or to the served projection.

* **Scope.** Candidates are stations (`location_type` 1) and standalone
  stops (0 without a parent); a pair needs a station on at least one side.
  Platforms are never candidates. Radius 150 m (haversine).
* **Rule A — same name.** Names are normalized — NFKD, combining marks
  stripped (é → e, ü → u), case-folded, every non-alphanumeric run to one
  space — and match when their normal forms are equal or become equal under
  the German transliteration (`ue` → `u`, `oe` → `o`, `ae` → `a`): "Zuerich
  HB" = "Zürich HB", "ZUERICH HB" = "Zürich HB", "Zürich, Binz" = "Zürich
  Binz". Numbers stay significant ("… Molino Nuovo 2" ≠ "… Molino Nuovo").
* **Rule B — same name minus a station qualifier.** Equal after dropping
  the generic tokens `bahnhof`, `bahnhofplatz`, `hauptbahnhof`, `hbf`, `hb`,
  `bf`, `bhf`, `gare`, `stazione`, `station` (both sides, remainder
  non-empty): "Bern, Bahnhof" → "Bern", "Basel, Bahnhof SBB" → "Basel SBB",
  "Zürich Wiedikon, Bahnhof" → "Zürich Wiedikon". This folds the tram/bus
  hub named after its station into it — the four border cases of D4 are all
  rule-B pairs. Taste call (Q1).
* **Rule C — a foreign feed's rail copy.** Different feeds, both carrying
  route type 2, at most 30 m apart, names irrelevant: "Genève Cornavin" is
  "Genève" (1.8 m), "Bâle Saint-Jean" is "Basel St. Johann" (16.1 m),
  "St. Gallen(CH)" is "St. Gallen" (0.0 m). 30 m keeps "Lugano FLP"
  (67–122 m from the nearest "Lugano" record, a separate railway) out of
  "Lugano".
* **Clustering.** Matched pairs are joined transitively (union-find); the
  cluster's winner is its anchor and any member farther than 150 m from the
  anchor splits off again — the chain Lancy-Pont-Rouge (SBB) ← SNCF copy →
  "Lancy-Pont-Rouge, gare" would otherwise pull the bus hub 241 m away into
  the rail station.
* **Winner.** Ordered, deterministic: (1) the most defining mode — the
  lowest rank in `seed_lib.TRANSPORT_MODES` order (rail, tram, metro, …,
  bus), so the icon, the presence band and the colour never change through
  a merge; (2) the most routes; (3) a station over a stop; (4) the home
  feed for `adm0_iso` (`f-u0-switzerland` for CH; none elsewhere yet); (5)
  the spelling with non-ASCII letters ("Zürich HB" over "Zuerich HB"); (6)
  the name, then the id, lexicographic. "Most routes" alone fails on the
  hubs: "Bern, Bahnhof" has 69 routes against "Bern"'s 52 and would rename
  the main station.
* **Served content.** The winner keeps `onestop_id`, name, position, feed,
  operator and `location_type`; it receives the union of
  `route_types_basic`, `route_types`, `route_onestop_ids`, `agencies` and
  `agency_onestop_ids` (parsed, united, re-serialized in Transitland's
  spelling — `"[2, 3]"`). **`routes` is omitted from every served
  record**: no consumer reads it, it is two thirds of the attribute bytes,
  and a union of route objects cannot be kept consistent with the unioned
  route ids without parsing 2.7 KB per record. Every other attribute is
  passed through unchanged. No property is added to the tiles — the audit
  and the logs are the review surface.
* **Platforms stay as they are.** A platform's `parent_station` value is
  kept verbatim: the styles test presence only, below z17 the platform hides
  behind a station record that is now the winner within 150 m, and from z17
  the detail band draws the boarding positions alone.
* **Measured effect** (the 63-tile sample): A links 55 pairs, B 45, C 4;
  39 clusters absorb 69 records; every cross-feed copy in the inventory
  above is absorbed, including all five Zürich HB copies and all 13
  station-typed foreign copies inside Switzerland; nothing in the 326
  unlinked pairs is merged. Known residuals, left to collision as today:
  differently named hubs ("Basel, Badischer Bahnhof" is Basel Bad Bf's bus
  hub, 96 m), long-distance bus stops ("Chur train station", 23 m, a
  standalone stop), the French regional feed's own pairs.

### D6 — Cache per tile, freshness, rotation

* **Table** `transitland_tile_cache` (migration-created, unmanaged model
  over it — the `availability_tile_cache` pattern; a derived cache, not a
  copy of the stops): `kind` (`raw` — Transitland's bytes at the parent
  zoom; `merged` — the tile's served records), `z`, `x`, `y`, `revision`,
  `payload bytea`, `meta jsonb` (counters, upstream tiles, durations),
  `created_at`, `expires_at`; primary key `(kind, z, x, y, revision)`. The
  merged row may hold the pickled records (19 ms per request) or MVT bytes
  (52–70 ms) — the benchmark decides; it is a private cache.
* **TTL.** `TRANSITLAND_PROXY_CACHE_TTL_DAYS`, default **4** — the
  passthrough's `max-age`, so the proxy is at least as fresh as today
  (today's tiles also sit in Martin's memory for the life of the process).
  One day would follow Transitland's rebuild cadence at four times the
  upstream requests (Q2).
* **Stale-while-revalidate.** An expired row serves while one request (a
  lock in Django's cache framework) rebuilds it; the others get the stale
  answer. On an upstream failure a stale row serves for up to seven days
  past its expiry (D8); rows older than that are deleted, on every write of
  the table — no scheduled job.
* **Upstream requests.** At most one per upstream tile per TTL, shared by
  every tile whose neighbourhood contains it. A zoomed-in session over one
  z12 tile costs nine requests where today's passthrough costs up to 21 per
  Martin process; an isolated single z14 tile view costs nine where today
  costs one. Either way it scales with what the map shows, not with a
  schedule — no tier decision is needed for Phase 1.
* **Rotation.** `transitland_stops` joins `VERSIONED_TILE_SOURCES` with a
  `revision` entry (`TRANSITLAND_MERGE_REVISION`, no table dependencies):
  every served style appends `?v=<hash>` to its transitland tile URLs and a
  rule revision rotates them all — browsers, Bunny and the nginx-cache tier
  refetch, Martin has restarted on the deploy anyway (its watcher), and the
  cache rows of the old revision are never read. No purge, no manual step.
  The Bunny purge tag `tiles:transitland_stops` stays for manual purges.
* **Size.** Raw rows are 0.3–2.9 MiB per z12 tile, merged rows 0.25–0.32
  MiB; the table holds one of each per tile viewed in the last TTL — a few
  hundred MiB if all of Switzerland and its border were viewed.

### D7 — The upstream switch, rollout and rollback

`martin_sync` keeps generating the passthrough exactly as today **unless
`TRANSITLAND_PROXY_UPSTREAM` is set**; then the `transitland_stops` entry
gets `url: <upstream>/transitland_stops/{z}/{x}/{y}.pbf`, loses its
`apikey` header (the proxy adds it; the key no longer sits in the generated
`martin.yaml`), and keeps everything else — `format: mvt`, zooms, cache,
`cache_control`, `convert_to_mlt`, `attribution`. The command logs which
form it generated.

* **Values.** k8s (staging, production):
  `http://wd-backend-api.<namespace>.svc.cluster.local:8008` in the
  backend env that the migrate job's `martin_sync` reads — a burginfra
  value. Shared dev stack: `http://host.docker.internal:8000` in
  `config/.env` (opt-in; the dev server must run) plus `extra_hosts` on the
  compose martin service. Lane: `scripts/lane-martin.sh` passes
  `--add-host=host.docker.internal:host-gateway` and the lane's dev-server
  port when it generates the lane's `martin_sync` copy.
* **Rollout per environment.** Deploy (migrate creates the table, the job
  renders the proxy URL, the watcher restarts Martin) → verify (curl the
  endpoint in the pod, the benchmark and audit commands, frames of the four
  border cases and of Zürich HB at z16) → `map_seed` with the drop retired
  (D9). Between the deploy and the seed the drop is still active: harmless
  for every cluster of the sample, a rare foreign-record winner hidden for
  a few hours.
* **Rollback.** Unset the setting and run `martin_sync` (Martin restarts):
  Transitland direct, today's bytes. The seed's change is independent
  (re-seed the previous revision if needed). The table can stay.

### D8 — Failure handling and concurrency

* **Upstream.** `httpx` with `TRANSITLAND_PROXY_UPSTREAM_TIMEOUT` (default
  4 s) per tile, two retries on 5xx, the nine neighbourhood fetches
  concurrent (a small thread pool). A 401/403 (key) or 429 is not retried.
* **All or nothing.** If any of the nine tiles cannot be loaded and decoded,
  or the merge raises, **no merged row is written** — a half-informed merge
  is exactly the border inconsistency of D4. The request falls back (below)
  and the next request tries again.
* **Fallback order.** A stale merged row of the parent (≤ 7 days past
  expiry) → else Transitland's own tile at the requested zoom, unmerged
  (today's bytes, not cached) → else 503. Martin's memory and the edge's
  serve-stale sit in front of all of it.
* **Schema check.** Every record needs `onestop_id`, `stop_name`,
  `location_type` and a geometry; anything else is a failure (fallback +
  WARNING to Sentry). A renamed attribute at Transitland surfaces within
  one TTL instead of merging silently wrong.
* **Workers.** A build holds a sync gunicorn worker for ≈ 0.5 s of CPU plus
  the network round (≤ 4 s with the timeout) once per parent per TTL;
  Martin's cache absorbs everything else. A cold area's first view costs
  its parent's build; the 20 other tiles of the family are then 19–70 ms.

### D9 — The styles after the switch

* **The foreign-feed drop retires.** The proxy absorbs every station-typed
  foreign copy inside Switzerland that the sample holds (13 of 13), so
  `_transport_presence_not_a_foreign_twin` has nothing left to hide — and
  it becomes harmful: a cluster whose winner is a foreign record (a foreign
  rail copy against a home record of a lower mode rank, or equal rank with
  more routes) would vanish from the CH presence bands. It is removed from
  the three station filters after the audit on staging lists no unmerged
  station-typed foreign record in CH (`STYLE_COMPOSITION_REVISION` bump,
  `map_seed`, the `tests/apps/basemaps` foreign-feed scenarios become
  merge scenarios). Should the audit find residuals, they are listed and
  the drop stays until the rules catch them.
* **Nothing else changes.** `.mlt` + `encoding: mlt` stay (D2), the
  sort-key collision rule stays (distinct neighbouring stops still rely on
  it), the interactive overlay never had the drop.

### D10 — Legal and attribution

Interline's terms put obligations on Wodore that the passthrough has not
met since #452; they are tasks of Phase 1 and a gate for going live.

* **(a) Attribution link.** The catalog's Transitland attribution must link
  the name to `https://www.transit.land/terms`. `map_seed.py`: the source
  row (`"url": "https://www.transit.land"`) and the `transport-stops`
  legend link; the existing `ExternalLink` rows are updated in place (no
  stale homepage link survives a re-seed). `tile_server/config/martin.yaml`'s
  TileJSON `attribution` gets the same href for consistency. The
  attribution is "clearly visible to end-users" through the map's
  attribution control — to be confirmed in the frontend (read-only here).
* **(b) Feed licence audit.** Before the switch on production, enumerate
  the feeds whose records the merged tiles of the covered region carry
  (`feed_onestop_id`, `operator_name`, `agencies` — the audit command lists
  them per tile): SBB and the Swiss feed (`f-u0-switzerland`), ÖBB,
  Trenitalia/Trenord, SNCF, NS, DelFi, the French and Italian regional
  feeds at the borders, CFL/SNCB if their records reach the tiles. For each:
  Transitland's feed registry licence flags (`license_redistribution_allowed`,
  `license_create_derived_product`), the operator's GTFS licence terms, and
  any attribution text the terms page requires. Recorded in `docs/transitland-feeds.md`. A feed that forbids
  redistribution or derived products, or demands an attribution the catalog
  cannot show, is excluded by data — the proxy drops its records before the
  merge (`merge.py` feed list, a revision bump).
* **(c) Terms of use.** The app has none. A terms-of-use document (owner
  and legal; de/en/fr/it; linked next to `/data-policy` and from the
  account flow) must carry: the licensor liability disclaimer the ToS
  requires ("a disclaimer of all liability of Interline (or generally, your
  'licensors')"), the "as is"/no-warranty statement for third-party data,
  the third-party data and ODbL notes, and the attribution list.
* **(d) Tile-only exposure.** The stops are served as the map's tiles and
  nothing else: the proxy answers `{z}/{x}/{y}` at z11–14 only, there is no
  feature, lookup, bbox or JSON endpoint, the path is outside `/v1/` and
  the OpenAPI schema, `robots.txt` disallows `/tiles/`, and the endpoint's
  own URL is `no-store` behind Martin.

### D11 — Phase 2 sketch: transit as geoplaces (not a design)

A sketch of the shape, to be proposed as its own change.

* **Places.** Every station, standalone stop and platform becomes a
  `GeoPlace` of the `transport` domain: `name` = `stop_name`, `location`,
  `kind` = the most defining mode's kind — the slugs of `categories.0025`
  (`rail`, `tram`, `metro`, `bus` … under `map → transport`), `importance` derived from the route count (today's
  `length(route_onestop_ids)` proxies become a real field), `extra` =
  `{onestop_id, feed_onestop_id, stop_id, location_type, parent_onestop_id,
  route_types_basic, route_types, route_onestop_ids, agency_onestop_ids,
  operator_name, operator_short_name, operator_onestop_id, adm0_iso,
  adm1_iso}`, `protected_fields` for the Transitland-owned ones.
* **Sources and dedupe.** One `GeoPlaceSourceAssociation` per feed record
  (`organization` = Transitland, `source_id` = `onestop_id` + feed,
  `source_props` = the raw record incl. `routes`, `update_policy` /
  `delete_policy`). The import resolves a record through
  `GeoPlace.update_or_create` the way hotels and restaurants do: the same
  rules A/B/C decide "same place", the absorbed records become further
  source associations of the winner, which keeps its name and position and
  unions the transit details. The proxy's `merge.py` and fixtures are
  lifted as they are.
* **Refresh.** A management command over the z12 3×3 tiles of a bounds
  (the crawl and quota arithmetic of the first version, on a django-q2
  schedule) — or a feed-by-feed import once Transitland's REST endpoints
  are preferred. A nightly job fits the free tier for Switzerland + border
  (2,496 tiles).
* **Tiles.** `get_geoplaces_for_tiles` with `category_tree=transport`
  (the accommodations-overlay pattern, `?category_tree=…&cache_ttl_days=1`,
  `VERSIONED_TILE_SOURCES["geoplaces"]` already rotates on place edits).
  The tile function gains the transit projection — `onestop_id` as the
  feature id (`promoteId`), `route_types_basic` as the `"[2, 3]"` string
  the style needles and the popup parse, `parent_station` present/absent —
  or the styles and the popup move to arrays and a `has_parent` flag.
* **Styles.** The three `transitland_stops` sources re-point to
  `geoplaces?category_tree=transport` (`.mlt` as the geoplaces overlays
  do); `TRANSPORT_SOURCE_ID`, the twins manifest's Transitland `id`
  property and the `tiles:transitland_stops` purge tag are replaced by the
  geoplaces ones.
* **Selection and popup.** The transport selection entry
  (`selection/entries/transport`) and `WdTransportPopup.vue` read
  `stop_name`, `onestop_id`, `operator_name`, `route_types_basic` from the
  feature; a geoplace feature carries `slug`, `name`, `kind` and `extra`,
  so the entry becomes a geoplace entry with a transit detail sheet (source
  link to Transitland's stop page through the organization's
  `link_pattern`), and the place slug makes the deep link possible that nothing persists
  today (no `onestop_id` is stored anywhere).
* **Retirement.** Unset `TRANSITLAND_PROXY_UPSTREAM`, remove the
  `transitland_stops` passthrough from `martin.yaml`, delete
  `basemaps/transit_tiles/` and the cache table.

## Risks / Trade-offs

- **Sync workers in the tile path.** The build runs on a gunicorn sync
  worker (3 in production): ≈ 0.5 s CPU plus ≤ 4 s network once per parent
  tile per TTL, behind Martin's cache and the edge's. A cold cache after a
  burst of first views queues builds; the lock keeps one build per tile.
- **Position quantization.** z13/z14 tiles inherit the z12 grid (1.6 m at
  CH latitudes): station and hub icons never visibly move; the z17+
  boarding positions land on the lattice and two platforms closer than 1.6
  m share a spot (Q3; the alternative is a second data path per zoom).
- **Staleness as today** (four days plus the edge), and a tile pair whose
  rows were built from different upstream builds can differ in a buffered
  record's attributes for up to one TTL.
- **Upstream requests for isolated views** are nine where today's are one,
  until the area's tiles are viewed again; bounded by nine per z12 tile per
  TTL and small in absolute terms (the proxy logs the daily count).
- **False merges.** Rule B folds a hub into its station by name; a stop
  named like a nearby station minus a qualifier would join it. The sample
  shows none, the qualifier list is data, every cluster is printed by the
  audit, and a corrected rule is a revision bump — every `?v=` rotates and
  the copy is repaired within one request per tile.
- **False splits** (differently named copies) remain — collision hides
  those that overlap, as today.
- **Foreign-record winners** are now served in CH: a foreign copy with a
  better mode rank or more routes than the home record keeps the
  operator's spelling ("Zuerich HB"). None in the sample; the audit lists
  them; the home feed's rank position is a taste call (Q5).
- **Schema drift** at Transitland: required attributes are checked per
  record; a rename falls back to today's tiles and alerts within one TTL.
- **DB growth** is bounded by the tiles viewed in a TTL (≈ 1–3 MiB per z12
  tile); stale rows go after seven days.
- **Terms.** The attribution fix, the feed audit and the terms of use are
  prerequisites of the production switch, not of the code; the audit can
  exclude feeds by data.

## Migration Plan

1. **PR 1 — proxy and switch.** `basemaps/transit_tiles/` (codec, rules,
   cache, view, audit, benchmark), the migration, the route, the settings,
   the `martin_sync` switch, `VERSIONED_TILE_SOURCES`, tests from the
   recorded fixtures (two 3×3 z12 blocks and the four border cases),
   `docker-compose.yml` / `scripts/lane-martin.sh` plumbing,
   `config/.env.template`. Setting unset everywhere: behaviour-neutral.
2. **Staging switch.** The burginfra value; deploy; benchmark, audit and
   frames; measure the upstream requests per day; the feed list for (b).
3. **PR 2 — styles and attribution.** Retire the foreign-feed drop
   (after the audit), the `/terms` attribution links, AGENTS.md (the
   proxy, the setting, the TTL, the commands, the rollout and rollback,
   the legal notes). `map_seed` on staging.
4. **Production**, once (a)–(d) of D10 are done: the value, deploy,
   `map_seed`. Rollback per D7.
5. **Phase 2** as a new change (`transit-as-geoplaces`); it deletes this.

## Open Questions

- **Q1 — Taste (unchanged).** Rule B (a hub joins the station it is named
  after — all four border cases are such pairs), rule C's 30 m
  name-agnostic cross-feed merge, the qualifier list, 150 m.
- **Q2 — TTL.** Four days (as fresh as today, fewest upstream requests) or
  one day (Transitland's rebuild cadence, four times the requests)?
- **Q3 — Quantization.** Is the z12 lattice acceptable for the z17+
  boarding positions? If not, z13/z14 requests take a second path: the
  upstream tile at that zoom, filtered by the z12 cluster map (full
  precision, one more fetch per tile, ids shared within one rebuild).
- **Q4 — Legal.** Who writes the terms of use (c), and what does the feed
  audit (b) find — attribution texts to add, feeds to exclude?
- **Q5 — Winner ranking.** The home feed ranks after mode and route count;
  with the drop gone a foreign winner is served. Prefer the home feed
  before the route count?
- **Q6 — Tier.** Irrelevant for Phase 1 (no scheduled consumer; D6). It
  returns with Phase 2's refresh cadence and bounds.
- **Q7 — burginfra.** The `TRANSITLAND_PROXY_UPSTREAM` value for staging
  and production — who lands it, and when relative to PR 1.
