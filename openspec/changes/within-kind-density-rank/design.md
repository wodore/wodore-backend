# Design: within-kind-density-rank

## Context

Everything below was read in code on `main` at `41a9d94d74` (PR #632) and
measured on this lane's database `docs_openspec_within_kind_density_rank`
(a `wodore_template` clone made 2026-12-31: 441,940 public + active
geoplaces, last place `modified` 2026-09-03 — a September data state, so
counts are indicative, production carries more places). The template clone
predates migrations 0077/0078 (no `kind_id`, none of the three tile
functions), so the tile function itself was read, not probed; every number
about places comes from a Python port of the gates over the snapshot
(`scripts/benchmark/poi_density_frames.py` is the committed form of that
probe). Frontend facts are from `wodore-frontend-quasar` at `origin/main`
`ffc6290182` (#434, 2026-12-31), read with `git show`.

### Why importance cannot rank within a kind

`GeoPlace.importance` is written once by `geoplaces_import_osm`
(`_calculate_osm_importance`): the kind's `importance_range = (min, base,
max)` from `geometries/config/osm_*.py`, plus fixed tag bonuses (name +5,
brand +5, operator +3, website +8, phone +4, opening_hours +3, image +2,
wikipedia +12, cuisine +3, email +2; −10 unnamed, −5 without phone and
website), clamped to the range. The result is a few discrete values per
kind:

| family | n | p10 | p50 | p90 | ≥ 50 | ≥ 60 | ≥ 65 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| restaurant | 56,236 | 40 | 48 | 60 | 46.8 % | 28.6 % | 0.02 % (13) |
| health_and_emergency | 21,768 | 45 | 55 | 65 | 66.5 % | 29.8 % | 16.1 % |
| outdoor_services | 7,208 | 21 | 67 | 81 | 81.1 % | 69.4 % | 53.0 % |
| groceries | 53,983 | 20 | 43 | 60 | 36.6 % | 12.0 % | 0 % |
| shopping | 9,450 | 30 | 35 | 45 | 2.9 % | 1.1 % | 0.7 % |
| tourism | 107,461 | 15 | 23 | 47 | 9.1 % | 2.6 % | 1.6 % |
| services | 5,260 | 30 | 33 | 45 | 3.8 % | 0 % | 0 % |
| finance | 5,428 | 15 | 45 | 60 | 39.6 % | 18.3 % | 0 % |
| utilities | 23,565 | 20 | 25 | 30 | 0.1 % | 0 % | 0 % |
| automotive | 100,940 | 10 | 10 | 25 | 1.3 % | 0 % | 0 % |

Restaurant histogram (top values): 60 → 16,044 · 45 → 9,793 · 40 → 4,520 ·
48 → 6,409 · 55 → 3,358 · 30 → 1,896 · 51 → 2,494; the maximum is 80 and
only 13 places are ≥ 65. Groceries: 35 → 6,717 · 50 → 8,389 · 60 → 6,484
· 20 → 3,610 · 30 → 4,281. A gate at 65 hides all but 13 restaurants; a
gate at 50 shows 46.8 % of them at once.

### The frames today (presence, before collision culling)

Eligible presence icons per phone frame (360 × 800 CSS px, centred as
named), transit and accommodations excluded, the gates of
`seed_lib.POI_PRESENCE_SPECS` at `41a9d94d74`:

| frame | z13 | z14 | z15 | z16 | advisor's target (city / village) |
| --- | --- | --- | --- | --- | --- |
| Bern | 64 | 206 | 112 | 47 | 10–15 / 20–25 / 30–35 / 35–40 |
| Zürich | 146 | 210 | 121 | 73 | — |
| Kandersteg | 0 | 3 | 2 | 4 | 2–5 / 4–8 / 6–12 / 8–15 |
| Eyholz | 3 | 3 | 3 | 9 | — |

The advisor's *rendered* Bern counts were 18 / 27 / 39 at z13–15 — a frame
culls roughly 3–8× against basemap labels — so eligible counts are the
lever, not the target. Two facts in the table drive the design:

* **the city step**: Bern's restaurants are 0 eligible at z13–15 (bars
  65 and 50; the presence floor is z15) and 71 at z16 — the kind pops in
  as a block;
* **the village hole**: Kandersteg has 20 drawable places in its z14
  frame (10 restaurants of importance ≥ 48, 3 groceries, 4 outdoor, 1
  health, 2 tourism) and shows 3.

### The code the change touches

* `get_geoplaces_for_tiles` (migration `geometries.0078`): two paths.
  The **clustered path** (`z <= cluster_max_zoom + offset`) aggregates
  `geoplaces_cluster_membership` — the shared SQL core behind
  `/v1/geoplaces/near` — into cluster features (`is_clustered`) and a raw
  twin of graduated individuals (`NOT is_clustered`); the **raw path**
  reads the places directly with the optional `categories` / `sources`
  aggregation. `elevation` is the precedent for an opt-in property
  (`fields` names it; NULL is omitted; non-opting tiles are
  byte-identical; migration 0077). Cluster features never carry opt-in
  properties. The DB tile cache keys on `md5(query_params::text ||
  cache_version)` — the injected `?v=` is a query parameter for Martin,
  so a version change rotates the DB cache with the CDN and browser
  caches (openspec `tile-asset-versioning`).
* `geoplaces_cluster_membership` / `geoplaces_cluster_grid_size`: the
  count-sync invariant (openspec `geoplaces-near`, pinned by
  `tests/apps/geometries/test_geoplaces_near.py::TestClusterCountSync`).
  `is_clustered` is a function of `(z, cluster_max_zoom,
  importance_threshold, importance, grid)` only.
* `basemaps.tile_assets.VERSIONED_TILE_SOURCES["geoplaces"]`: `revision:
  2` (bumped by 0078 for a function-body change), `deps` over the five
  tables the function joins, `visible` = the count of `is_active AND
  is_public` geoplaces — "#632 made the version hash include the
  visible-row count". A recompute that does not touch `modified` would
  not rotate (the documented gap that the `visible` count closed).
* `seed_lib`: the two POI overlay templates (`poi-overlay` full/subset)
  and the presence template (`poi-presence`), the bindings
  (`POI_BINDINGS`, `poi_presence_bindings` — the presence row copies the
  overlay's tile-URL bindings through `POI_TILE_BINDING_KEYS` so both
  request identical tiles), the gates (`importance_gate`, `gated_filter`,
  `ungated_filter`, `PresenceBand.filter/plate_filter`), the sort key
  (`_poi_sort_key`: `-(importance × 10 + 5 when named)`;
  `_cluster_sort_key` is its second operand), the hover plate
  (`_overlay_hover_plate` composes the raw layer's filter), the twin
  (`_selected_icon_twin`, filter `matches_nothing`, manifest filter =
  the ungated one).
* The frontend readers of these documents (read-only):
  * `importanceGateAllRawZoom` / `memberRevealZoom`
    (`src/selection/cluster-behavior.ts`): recursively finds every
    `["step", ["zoom"], …]` in the raw layer's filter and takes the
    **maximum** last-stop zoom — the zoom a picked cluster member is
    revealed at (capped at 17).
  * `twinMirrorFilter` / `mirrorTwinFilter`
    (`src/components/map/selection-twins.ts`): drops every **top-level
    `all` clause that reads `zoom`** when mirroring the icon layer's
    filter onto the prepared twin; the backend's `ungated_filter` is
    the same rule.
  * the type filter (`overlay-config-store.ts` `applyFilter`):
    `map.setFilter(layerId, expr)` **replaces** the authored filter of
    every `config.filters[].mapLayers` layer and writes `null` on
    "select all" — today's importance gate already vanishes after a
    type-filter interaction (documented in D6 of `map-style-templates`).
  * no frontend code reads `symbol-sort-key`; twins carry none.
* `geoplaces_import_osm`: a manual management command (PBF / Overpass /
  diff modes), per-place upserts and a bulk path; `_cleanup_deleted_places`
  deactivates stale places at the end. The only writer of places at scale.

### Practice elsewhere

* **Mapbox Streets v8 `poi_label.filterrank`** — "a value from 0-5 used
  to customize label density … relative to the current zoom level. For
  example, the same POI might have `filterrank=5` at z10 while having
  `filterrank=1` at z14" (Mapbox Streets v8 reference,
  docs.mapbox.com/data/tilesets/reference/mapbox-streets-v8). In **Mapbox
  POIs** the value is a *per-tile percentile*: "all categories are ranked
  together in each tile by popularity, category, brand, and data
  completeness. The top 1 % get 1, the top 2 % get 2, the top 5 % get 3,
  the top 15 % get 4, and the rest get 5", and below z18 the tileset
  "drops POIs close to a higher-ranked POI to reduce label collisions"
  (docs.mapbox.com/data/tilesets/reference/mapbox-poi). Both rank by
  *global* prominence (popularity, brand), not by local density, and both
  are computed **per tile zoom** — Mapbox serves POI tiles to z18.
* **OpenMapTiles `poi.rank`** — "The POIs are ranked ascending according
  to their importance within a grid. The `rank` value shows the local
  relative importance of a POI within its cell in the grid … reduce label
  density at z14 … less than `rank=10` … at z17, you can show all POIs"
  (openmaptiles.org/schema); `layers/poi/poi.sql`:
  `row_number() OVER (PARTITION BY LabelGrid(geometry, 100 * pixel_width)
  ORDER BY CASE WHEN name = '' THEN 2000 ELSE poi_class_rank(class) END)`.
  An ordinal per 100-px cell by class importance — a per-cell quota with
  arbitrary tie-breaks. Planetiler's port "assigns the feature rank from
  order in the tile at render-time"; tilemaker's `GetPOIRank()` is a
  static per-tag rank, not a density measure. Google publishes no
  equivalent field; nothing to compare.
* None of these ranks *by isolation*; all rely on a continuous global
  score (popularity) to spread a dense area over zoom. Wodore's only
  global score is the quantized `importance` — which is why a local,
  continuous measure is needed here.

### Tooling facts established for this design

* **Validator + runtime probes** (2026-12-31) ran the proposed shapes
  inside the REAL bound restaurant overlay document
  (`fixtures/style_parity/restaurant--medium--full.json`) on
  `@maplibre/maplibre-gl-style-spec` **26.4.4** (the backend's CI pin; the
  frontend checkout's installed copy) **and 26.11.0** (the frontend's
  `package.json` range) via `validateStyleMin`, `featureFilter` and
  `createPropertyExpression`:
  * a filter with the importance clause AND a second `step` on `zoom`
    (the density ladder) validates and compiles on both;
  * `[">=", ["coalesce", ["get", "isolation_m"], 3000], ["step", ["zoom"],
    1600, 13, 800, 14, 500, 15, 250, 16, 0]]` evaluates as intended
    (2,800 m → in from z12; 800 m → in from z13; 265 m → in from z15; a
    missing property → in everywhere; a cluster feature → out);
  * the sort key `["-", 0, ["+", ["*", 10, ["get", "importance"]],
    ["*", 2, ["-", 5, rank]], named]]` with `rank` a `case` on the
    coalesced property is accepted; a zoom-dependent rank weight is
    accepted ONLY as a top-level `step` on `zoom` with feature-only
    outputs (a nested `interpolate` or `step` on `zoom` is rejected:
    "zoom expression may only be used as input to a top-level step or
    interpolate expression") — the constant weight avoids the question;
  * a property read without `coalesce` on a feature lacking it logs
    "Expected value to be of type number, but found null instead. Falling
    back to false" — every read of `isolation_m` coalesces.
  * the frontend readers, ported to the probe: `importanceGateAllRawZoom`
    returns 16 for the proposed overlay filter (the family's all-raw
    zoom, as today), `twinMirrorFilter` returns the filter without the
    density clause.
* styl v0.0.6 was not available on this lane; the committed sample goes
  through the CI `map-style-spec` job (tasks 1.8 and 1.13).
* **Snapshot measurements** (the probe the tasks commit): scipy `cKDTree`
  over local metres; isolation among drawable places per family; tile-cell
  counts; per-frame eligible counts. Numbers in D1–D3.

## Goals / Non-Goals

**Goals**

* A visibility order WITHIN a kind that does not depend on `importance`:
  isolated places draw before crowded ones, at every zoom.
* Villages show their drawable places from the family's floor; cities stay
  near the advisor's targets WITHOUT hiding whole kinds — no kind-wide
  holes, no 0 → 72 steps.
* Data-only rollout and tuning: bindings, re-seedable, reversible in the
  admin; A/B on staging without a deploy between the arms.
* No frontend change; the frontend's three readers of the raw filter keep
  their contracts; `poi.icon_scale` untouched; the subset profile
  untouched.
* The cluster-count sync invariant and the membership helper untouched.

**Non-Goals**

* A per-kind zoom floor / kind-level prominence (D6 option C of
  `map-style-templates`) — the cross-kind question; this change answers
  the within-kind one. The kind floors it introduces are a by-product.
* Accommodations, huts and transit: their presence is ungated or
  mode-floored; they are neither measured nor gated here (they also do
  not count as neighbours — a documented limitation, D2).
* Cross-family crowding: that is the collision system's job (sort key +
  `icon-padding`), not the gate's (D2).
* A server-side density threshold in the tile function (a `min_isolation`
  parameter) — it would have to live in the membership helper and be
  forwarded on cluster clicks (D5).
* The frontend filter-composition fix; user-facing visibility knobs.

## Decisions

### D1 — The density signal: isolation distance, not a cell count

**Options**

* **A. Cell-count rank (the advisor's "1–5 per cell", OpenMapTiles'
  `rank`).** Per band, count the like places in the place's grid cell and
  map the count to 1–5; gate `rank <= c(zoom)`.
* **B. Isolation distance (recommended).** Per place, the distance to
  the k-th nearest like place — "fewer than k like places within
  `isolation_m`"; the style compares it with a zoom ladder T(z).
* **C. Isolation bonus added to `importance` (the advisor's
  alternative).** One number, `importance + bonus(isolation)`, through
  today's gate shape.
* **D. Mapbox-style per-tile percentile rank.** Per tile and zoom, rank
  the tile's POIs together; the top x % get 1, …
* **E. Per-cell quota (OpenMapTiles `row_number`)**: the top N per cell
  by importance, then arbitrary.

**Measurements** (same family, drawable neighbours; per-frame eligible
presence icons, kind floors for the importance clause, today's floors):

| policy | Bern z13 / z14 / z15 / z16 | Kandersteg |
| --- | --- | --- |
| A — cell = tile one zoom below, ceiling 20 × 2^(z−14) | 1 / 0 / 88 / 93 | 1 / 20 / 17 / 14 |
| B — d20, T = 1600 / 800 / 500 / 250 | 31 / 132 / 117 / 73 | 9 / 20 / 17 / 14 |
| B — d20, T = 2000 / 1000 / 600 / 300 | 18 / 76 / 78 / 67 | 9 / 20 / 17 / 14 |

* **A flips whole cells.** Every restaurant in a Bern old-town z14 cell
  (58–225 per cell) shares one count, so the cell's icons appear together
  when the ceiling passes its count: Bern goes 0 → 88 → 93 and the
  restaurant step survives. Counts saturate — the frame's 295 drawable
  restaurants sit in cells of 58–225 — so no ceiling separates the fringe
  from the centre.
* **B spreads.** The 20th colleague of a Bern restaurant is 138–670 m
  away (10th–90th percentile; median 333 m) while Kandersteg's is at the
  cap (the village's 10 drawable restaurants are all ≥ 1.7 km from a
  10th colleague): a ladder of halving thresholds reveals the fringe at
  z14, the centre at z15–16, everything at the ladder's end — and the
  village in full from its floor. Isolation is continuous (no cell
  borders), monotone in zoom by construction, and one integer per place.
* **C conflates two questions.** Importance decides WHAT is worth
  drawing (a kind's level); isolation decides WHEN, given the
  surroundings. Adding them lets a +30 bonus carry a fast-food counter
  (30–45) over a "no fast food" floor, and the bonus acts at every zoom
  of the ladder alike (a village restaurant at 48 + 30 = 78 draws from
  the family's first stop) unless the bonus itself is zoom-scaled — a
  second zoom expression, which is what B is, in a less readable shape.
  Kept as the fallback if a second filter clause ever proved a problem
  (it does not: see Tooling facts).
* **D needs per-zoom tiles.** Mapbox computes `filterrank` per tile zoom
  and serves POI tiles to z18; the POI sources here stop at `maxzoom` 14
  ("symbols re-place from z14 ancestors on deeper zooms"), so a z14
  tile would have to carry the ranks of every band, and the style would
  select one by zoom — four properties and a `case` on `zoom` to get what
  one distance and one `step` give. Also a percentile of a tile, not a
  property of a place: the same place changes rank at a tile border.
* **E is a cliff** — the N-th place draws, the (N+1)-th never, with
  nothing to distinguish them inside a kind.

**Decision — option B.** The tile property is the distance, named
`isolation_m`; the "density rank 1–5" of the owner's and advisor's
vocabulary is its quantization (used in the sort key, D6) — the gate reads
the metres.

### D2 — "Like": the same FAMILY, only drawable places

**Options** for the neighbour set: (1) the same kind (`category_identifier`),
(2) the same family, every place, (3) the same family, drawable places
only, (4) every POI family's drawable places (cross-family).

**Measurements**

| set | what it does | evidence |
| --- | --- | --- |
| same kind | a café among 40 restaurants is "isolated"; the frame's carpet is cross-kind | — |
| same family, all | invisible places crowd: a museum beside 30 guideposts ranks like a city restaurant | museums & top attractions (tourism ≥ 60): 20th tourism colleague 327–1,468 m (p10–p50) with the boards counted, while the 20th DRAWABLE tourism colleague is at the cap for three quarters of the family's drawable places; boards are 72.5 % of tourism and never draw before z15 |
| same family, drawable (recommended) | crowded = many places that could draw | the museum case disappears; fast food ≤ 45 does not crowd a restaurant |
| cross-family, drawable | measures frame crowding, i.e. what collision already handles; a binary city/village switch | d20 over all drawable POIs, T = 1600 / 800 / 400 / 150: Bern 2 / 7 / 12 / 27 eligible (empty), Kandersteg 9 / 20 / 17 / 14 (full) |

**Decision — (3).** `isolation_m` = distance to the 20th nearest public,
active place of the same family whose `importance` is at least the
family's **kind floor**. The floors are the last non-zero importance bar
each family's presence ladders settle on (proposal: restaurant 48,
groceries / shopping / services / finance 45, tourism 50, utilities /
automotive 50, health 45, outdoor none) and live in ONE module,
`server/apps/geometries/config/density.py`; `seed_lib` imports them to
build the presence importance clauses, so the set the import measures is
exactly the set the presence admits. An overlay row MAY admit a lower
importance than the floor through its own `raw_filter` (today's overlay
floor of 45 keeps fast food in the overlay) — the floor decides who
COUNTS as a neighbour, the bindings decide who draws. Accommodations, huts
and transit are neither measured nor counted (non-goal; extendable by
adding their floors).

### D3 — Parameters and the zoom bands

* **k = 20.** Small k measures the building, not the village: Kandersteg's
  core restaurants have their 5th colleague at 270–720 m — as close as a
  city's — but their 20th at the cap. k = 20 is the smallest k at which
  every village restaurant in the probe is isolated and Bern's centre
  (median 333 m) is not; larger k only moves the thresholds.
* **Cap 3,000 m.** Values beyond are reported as the cap. It must exceed
  the largest threshold of the coarsest band (2,000 m at z12–13); half of
  the drawable places of every family sit at the cap (restaurant d20
  nationwide: p10 282 m, p25 724 m, p50 = cap) — the measure is
  "town or open country" for half the data and continuous inside the
  towns.
* **Bands and starting ladders** (the `step` stops; thresholds in metres,
  non-increasing, the last one 0):

| | z12 | z13 | z14 | z15 | z16 | z17 |
| --- | --- | --- | --- | --- | --- | --- |
| presence (flipped families) | — | 2000 | 1000 | 600 | 300 | 0 |
| overlay = one zoom earlier | 2000 | 1000 | 600 | 300 | 0 | 0 |

  A place draws from the first zoom at or above its floor where its
  `isolation_m` is ≥ the band's threshold. Families with an earlier
  all-raw zoom end their ladder there (tourism presence: z16; overlays at
  their gate's last stop — the invariant of D6). Measured with ladder B
  (2000 / 1000 / 600 / 300, kind floors, today's presence floors except
  restaurant z15 → z14):

| frame | z13 | z14 | z15 | z16 | today |
| --- | --- | --- | --- | --- | --- |
| Bern | 18 | 76 | 78 | 67 | 64 / 206 / 112 / 47 |
| Zürich | 25 | 55 | 73 | 75 | 146 / 210 / 121 / 73 |
| Kandersteg | 9 | 20 | 17 | 14 | 0 / 3 / 2 / 4 |
| Eyholz | 18 | 37 | 27 | 22 | 3 / 3 / 3 / 9 |
| Bern restaurants | 0 | 13 | 6 | 12 | 0 / 0 / 0 / 71 |

  Cities land in or near the target band after culling (Bern z14 ≈ 76
  eligible vs 206; z15 78 vs 112; z16 67 vs 47 — the z16 frame is
  small, a little above target), restaurants no longer pop (13 → 6 → 12 →
  34 at z17 instead of 0 → 0 → 71 → 41), and villages show everything
  drawable from the floor (Kandersteg z14 3 → 20 eligible; above the
  advisor's 4–8, which is the owner's ask — the per-family floors and
  first zooms, not the mechanism, are the knob if that reads busy).
  These are starting points: PR B verifies frames on staging and tunes
  the thresholds per family (Zürich z14 reads low at 55 — its
  restaurants' d20 is 119–423 m; a 800 m stop would lift it).

### D4 — Where it is computed: a stored column, refreshed by the import

**Options**

* **A. In the tile function, per tile** (the task's "cheap window count
  over the cell"): exact for a tile-local count, always fresh, no schema.
* **B. A materialized column refreshed by the OSM import and a command
  (recommended).**
* **C. A DB function / materialized view** the tile function joins.

**Reasoning**

* A window count over the cell is cheap because it is tile-local — and it
  is the quantity D1 rejects. The isolation distance is a k-nearest
  neighbour query: per raw feature, the 20 nearest drawable places of the
  family within 3 km, from a halo (tile bbox + 3 km) the tile does not
  otherwise read. Set-based that is features × halo pairs. Estimated from
  the snapshot's densities (Zürich, the densest frame: 91 drawable POIs
  per km², 48 of them restaurants): a z14 restaurant tile ≈ 130 raw
  features × ≈ 2,800 halo restaurants ≈ 0.4 M distance evaluations; a z13
  tile in the transition zone ≈ 400 graduated twins of all families ×
  ≈ 8,000 halo places ≈ 3 M — roughly 0.1–3 s per COLD tile, once per
  tile per cache period (DB 1 day, CDN 7 days), recomputing the same
  values for every tile that shares a place. Bounded, and defensible —
  but it lives in the most delicate SQL of the repo, where the 0077 lane
  benchmark exists because a 30× regression hid in exactly such a join,
  and it buys freshness the data does not have: places change only when
  the import runs (and rarely, one at a time, in the admin).
* B costs seconds offline: a `cKDTree` per family over the drawable
  places (103,148 of 391,299) answers every kNN in under 5 s on this
  lane; one `UPDATE … FROM (VALUES …)` writes the column. Tile time pays
  nothing and the tile SQL gains one column. The import already ends with
  clean-up steps; the recompute is its last one, and `app
  geoplaces_isolation` reruns it alone (after a floor change, or for a
  database that predates the column) with `--report` printing the
  per-family quantiles and frame counts the tuning needs. A place saved
  outside the import (admin, `import_geoplaces`) has no value until the
  next run: **no value reads as isolated** (`COALESCE(…, 3000)` in the
  tile function) — the fail-open direction for a handful of rows, never a
  hidden place. (A lazy in-tile kNN for NULL rows is possible later if
  that handful ever shows.)
* C is B with the recompute in SQL: a self-join within 3 km over 391k
  places is tens of millions of pairs and minutes of window functions,
  for the same result the Python pass gives in seconds; a STABLE function
  per feature is A again.

**Decision — option B.**

* `GeoPlace.isolation_m`: `SmallIntegerField(null=True)` (the cap fits a
  smallint), `editable=False`, shown read-only in the admin; migration
  `geometries.0079` adds the column only — the previous image ignores it,
  inserts keep working.
* `geoplaces_isolation` command: `--families` (default the ten POI
  families), `--dry-run`, `--report` (the per-family quantiles and the
  frame counts of D3). The import calls the same function for the
  families it touched.
* The update sets `modified = now()` **only on rows whose value changed**
  (`… SET isolation_m = v.isolation_m, modified = CASE WHEN
  geometries_geoplace.isolation_m IS DISTINCT FROM v.isolation_m THEN
  now() ELSE geometries_geoplace.modified END`) — an unchanged re-run
  rotates nothing; a real change rotates `max(modified)` of
  `VERSIONED_TILE_SOURCES["geoplaces"]["deps"]` like any data edit, so
  the `?v=` follows the content with no new version input.
* The tile function reads the column; it never computes it. The
  transition twin joins `geometries_geoplace` by id for the column
  (D5).

### D5 — Tile projection: opt-in, both raw paths, never clusters, membership untouched

* `fields` naming `isolation_m` turns it on (the `elevation` rule): raw
  path features, the clustered path's graduated twin; absent on cluster
  features and on every tile that did not ask — non-opting consumers'
  tiles stay byte-identical, and the URL of an opted-in row is its own
  tile-cache namespace (`cache_key = md5(query_params::text ||
  cache_version)`).
* `COALESCE(gp.isolation_m, 3000)` in the projection: a NULL never
  reaches a client (a null property would make a non-coalesced filter
  fall back to false with a runtime warning — Tooling facts).
* The clustered path's twin comes from `membership`; the function LEFT
  JOINs `geometries_geoplace` on `membership.id` to read the column for
  `NOT is_clustered` rows only. `geoplaces_cluster_membership` and
  `geoplaces_cluster_grid_size` are **not modified**: `is_clustered`
  depends on nothing new, every cluster feature's `count` still equals
  the near endpoint's — the sync invariant holds by construction and the
  existing sweep (`TestClusterCountSync`) runs unchanged.
* A gated place vanishes (the style-filter semantics of D6 option A in
  `map-style-templates`), it does not "stay clustered": a server-side
  `min_isolation` tile parameter would have to be applied inside the
  membership helper and forwarded on cluster clicks — out of scope.
* `/v1/geoplaces/near` is unchanged; `isolation_m` as an opt-in near
  field is a possible follow-up, not needed.

### D6 — How styles use it: one clause, one invariant, one sort term

**Filter grammar.** A gated layer's filter is
`["all", ["==", ["get", "count"], 1], <importance clause>, <density
clause>]` where

* the importance clause is the family's kind floor —
  `[">=", ["get", "importance"], 48]` — (a band MAY keep a ladder; a
  kind-prominent band — health facilities — MAY keep today's ladder and
  bind NO density clause; an overlay row MAY keep a lower floor than the
  measured one, e.g. 45 for restaurants);
* the density clause is
  `[">=", ["coalesce", ["get", "isolation_m"], 3000], ["step", ["zoom"],
  <T below the first stop>, <z>, <T>, …, <all-raw zoom>, 0]]` — ONE
  top-level clause, reading `zoom` only inside its `step`.

**Invariants** (seed gate + tests):

1. **Same all-raw zoom.** The density `step`'s last stop equals the
   importance ladder's (the family's all-raw zoom): the frontend's
   `importanceGateAllRawZoom` takes the maximum of all steps, so a later
   stop would move a picked cluster member's reveal zoom.
2. **Zoom-dependent as a whole.** The clause is one `all` child that
   contains `["zoom"]`: `ungated_filter` (plates, twins, the published
   manifest filter) and the frontend's `twinMirrorFilter` drop it whole;
   a selected place rings and keeps its icon at any zoom.
3. **Non-increasing ladder, last output 0** — the count of admitted
   places never drops when zooming in (the existing
   `TestDensityNeverDropsWhenZoomingIn` contract, extended).
4. **Never on cluster layers** (clusters always draw and carry no
   `isolation_m`); the hover plate inherits it with the raw filter
   (`_overlay_hover_plate` copies the raw layer's filter — the plate
   exists exactly where the icon draws).
5. **Coalesced reads everywhere** (filter and sort key).
6. **Full profile only**; the subset template keeps its static count
   filter (no `all` / `>=` in the whitelist; nothing there reads the
   field).

**Sort key.** `["-", 0, ["+", ["*", 10, ["get", "importance"]], ["*", 2,
["-", 5, rank]], <named: 5>]]` with
`rank = ["case", [">=", iso, 2000], 1, [">=", iso, 1000], 2, [">=", iso,
500], 3, [">=", iso, 250], 4, 5]` and `iso` the coalesced property.
Importance stays the first key (its steps are ≥ 1 point = 10, the rank
term spans 0–8, the named term 5): inside one kind the more isolated place
wins a collision, then the named one. The absolute stops — not zoom-scaled
ones — keep the expression free of `zoom` (a zoom-dependent weight must
be a top-level `step`, Tooling facts) and still order what a frame holds
at a zoom. Cluster layers keep `_cluster_sort_key()`; twins carry none.
The overlay raw layer and both presence icon layers read the binding
`sort_key` (schema default = today's `_poi_sort_key()`).

**What this does to the two complaints.** Bern restaurants: 0 / 0 / 71 →
13 / 6 / 12 eligible at z14–16 (D3 table), the fringe before the centre,
the sort key putting the isolated ones in front of the collision. Kandersteg:
3 → 20 eligible at z14 — every drawable place of the village, from the
floor, whatever the city needed.

### D7 — Bindings and seed data: three hooks, disabled

* `tile_extra_fields` (type `string`, default `""`) on both overlay
  schemas and the presence schema: appended to the tile URL's `fields`
  list (`…&fields=…,elevation{{layer.tile_extra_fields}}`). Validation
  mirrors `tile_extra_params_problem`: empty or comma-prefixed tokens from
  the allowlist (`isolation_m`), each once, none already in the template's
  list; `MapLayer.clean()`, `MapStyleTemplate.clean()` and the seed gate
  reject anything else. `POI_TILE_BINDING_KEYS` gains it, so a presence
  row copies the overlay's value and the two tile URLs stay identical —
  the shared tile cache of D5 in `map-style-templates` is preserved.
* `sort_key` (type `json`, default today's key) on the full overlay schema
  and the presence schema; the subset schema has no sort key (not in the
  whitelist).
* The density clause lives inside the existing `raw_filter` / `*_filter`
  bindings (and `raw_plate_filter` / `*_plate_filter` stay the ungated
  forms — the seed derives them with `ungated_filter`).
* **Seed gate, new rule:** a bound filter or `sort_key` that reads
  `isolation_m` requires `tile_extra_fields` to request it on the same
  row — otherwise the gate passes everything (fail-open) and the key is
  inert, silently. The seed fails naming the row; `MapLayer.clean()`
  rejects the same combination.
* **Parity:** with every default in place the bound documents equal the
  parity fixtures byte for byte (the empty suffix leaves the URL, the
  default key is today's) — PR A changes no served document. PR B (the
  flip) binds the ladders and regenerates the fixtures and
  `MANIFEST.sha256` (the #632 precedent).
* **Ownership (D7 of `map-style-templates`):** untouched rows follow the
  seed; a curator's threshold edit on staging survives re-seeds and is
  reported; customized templates are left alone as a whole row (the two
  new tokens are re-applied by hand — the runbook step of
  `map-style-templates`).

### D8 — Caching, versioning, composition revision

* **Function body:** `VERSIONED_TILE_SOURCES["geoplaces"]["revision"]` 2
  → 3 with migration 0080 and its tile-cache purge — the 0078 precedent.
  Technically the opted-in URLs are a new namespace already (the `fields`
  value changes); the bump is the explicit, documented contract for "the
  function computes something new" and costs one cold CDN pass.
* **Data:** the column rides the existing aggregates — the import touches
  rows (count, `max(modified)`, the visible count) and the recompute moves
  `modified` only on changed values (D4), so a re-run that changes nothing
  rotates nothing and a change rotates everything that reads the tiles.
* **Styles:** binding flips are row edits (`modified` on the row) and
  template-token additions are template-row edits — `style_version`, the
  render cache and the ETags rotate through the existing inputs; the
  composed basemaps rotate with their presence rows. No
  `STYLE_COMPOSITION_REVISION` bump: it is for composer code ("changing a
  layout bumps `STYLE_COMPOSITION_REVISION`" — the composer's layout);
  the bound layers' sort key is row data.
* **Subset profile and the subset twin's URL:** the subset rows bind
  nothing (`tile_extra_fields` empty) — their URL and tiles are
  unchanged; they already live in their own namespace
  (`importance_threshold=101`).

### D9 — Rollout: mechanism off, flip by data, A/B on staging

1. **PR A — mechanism, behaviour-neutral.** Migration 0079 (column),
   the config module, the command and the import step, migration 0080
   (opt-in field, purge), the `revision` bump, the two bindings and the
   tokens (defaults = today), `density_gate()` / the sort-key builder,
   the seed gate rule, the committed density-gated sample, the tests, the
   frame script. Runbook: `migrate` → `app geoplaces_isolation --report`
   (backfill; rotates the geoplaces `?v=` once through `modified`) →
   `map_seed` (no-op for untouched rows; new tokens reach untouched
   templates).
2. **PR B — the flip, one family first.** Seed data for `restaurant`
   (presence z14 floor, floor 48, the ladders, `tile_extra_fields`,
   `sort_key`) → staging frames (Bern, Zürich, Kandersteg, Eyholz at
   z13–16, before/after) → thresholds tuned in the admin (A/B against a
   second overlay row is not possible; the A/B is before/after on frames
   and the admin's immediate revert) → the other nine families, their
   overlays and presence rows flipped together (same URL, same cache) →
   parity fixtures regenerated → production. The frontend needs nothing;
   the filter-composition PR is recommended before or with PR B (D6).
3. **Rollback:** rebind the previous `raw_filter` / `*_filter` /
   `sort_key` / `tile_extra_fields` values in the admin (immediate, no
   deploy) or re-seed the previous release's data (`map_seed` reclaims
   untouched rows; `--force-styles` for customized ones); the column and
   the function are harmless when nothing reads them; `migrate
   geometries 0078` from a one-off job reverses both (0080's reverse
   restores the 0078 function bodies and purges, 0079's drops the column).

## Risks / Trade-offs

- [A stored value goes stale between imports] → only the import, admin
  edits and `import_geoplaces` change places; a new or edited place has
  no value and reads ISOLATED (fail-open) until `app geoplaces_isolation`
  or the next import; the recompute is seconds. Accepted over a kNN in
  the tile function (D4).
- [The thresholds are tuned on a September snapshot] → PR B re-runs the
  frame script on staging data and tunes per family; thresholds are
  bindings, no deploy between tunings.
- [Villages may read busy (20 drawable icons in Kandersteg's z14 frame)]
  → the owner's report was that villages look EMPTY; the advisor's
  village band (4–8) is below what the floors admit — if frames read
  busy, raise the family's first zoom or floor (data), never the
  mechanism.
- [City z16 slightly above target (Bern 67 eligible vs 47)] → the z16 stop
  (300 m) is the knob; the frame script and staging frames decide.
- [The density gate is wiped by the frontend type filter] → same
  pre-existing limitation as the importance gate (D6 of
  `map-style-templates`); both gates vanish together after a type-filter
  interaction — the frontend filter-composition PR should land before or
  with PR B.
- [A gated place vanishes instead of staying clustered] → the
  style-filter semantics; acceptable above the family's raw floor (the
  importance gate behaves so today).
- [Two families' rows diverge (`tile_extra_fields` on the presence, not
  the overlay)] → the URL equality is pinned (`Presence tile URL equals
  the overlay's`) and the seed copies the binding with the other
  tile-URL keys; the seed gate names a row whose filter reads the field
  the URL does not carry.
- [A null property reaches a filter] → the tile function coalesces to the
  cap; filter and sort key coalesce too; a test pins that no raw feature
  of an opted-in tile lacks the property.
- [Importance floors let lower-importance kinds draw (fast food at 45)]
  → the floors are the families' last non-zero presence bars (48 / 50):
  fast food stays out of the presence and of the neighbour count; the
  overlay rows may keep their 45 floor (fast food in the overlay, as
  today) through their own binding. An owner decision recorded in the
  seed data.
- [The recompute moves `modified` on many rows] → once per real change
  (an import that added a village restaurant changes its 20 neighbours'
  values, not 400k rows); a no-op re-run moves nothing — tested.
- [Migration 0080 re-creates the function body] → the 0076/0078
  precedent: one statement per `RunSQL`, the pre-0080 bodies as reverse
  SQL, the cache purged before and after; the membership helper is not
  re-created.
- [Customized templates miss the two tokens] → reported by the seed, as
  every customized row is; re-apply by hand (runbook).

## Migration Plan

1. **PR A** — `migrate` → `app geoplaces_isolation --report` (backfill +
   the numbers for PR B) → `map_seed`. Verify on staging: every POI
   document equals the parity fixture; the geoplaces `?v=` rotated once
   (revision) and once more after the backfill (modified); an opted-in
   tile carries `isolation_m` on raw features only; a tile without the
   field is byte-identical to before; `/v1/geoplaces/near` counts still
   equal every cluster feature's.
2. **PR B** — `map_seed` (data). Verify: the frames of D3 on staging
   (screenshots + eligible counts per family per zoom, before/after);
   `dump_map_styles` passes styl and the maplibre validator; a picked
   cluster member still reveals at the family's all-raw zoom; a selected
   place rings below its gate; the type filter's limitation unchanged.
3. **Rollback** — D9.

## Open Questions

1. **"Like" set** — same family, drawable places (recommended), or the
   same kind (a café not crowded by restaurants)? And should
   accommodations and transit count as neighbours of the ten families
   (they do not today — D2)?
2. **k and cap** — 20 and 3,000 m (recommended; measured), or a smaller k
   with a smaller cap for a more "frame-relative" measure?
3. **Starting thresholds** — ladder B (2000 / 1000 / 600 / 300; cities
   near target, villages full) or ladder A (1600 / 800 / 500 / 250; cities
   fuller)? Tuned per family on staging in PR B — agreed?
4. **Kind floors** — the last non-zero presence bars (restaurant 48,
   groceries 45, tourism 50 …): fast food stays out of the presence and
   of the neighbour count, in the overlay through its own 45 floor;
   utilities and automotive are effectively floor-50 families (25 and
   1,329 drawable places nationwide) — keep, or lower?
5. **Restaurant presence floor z15 → z14** — the village ask needs the
   earlier floor; in cities the density gate keeps z14 at ≈ 13 eligible
   restaurants. Agreed?
6. **Health facilities without a density clause** (hospitals draw by
   importance alone; practices gated) — agreed?
7. **Frontend filter-composition PR** — before PR B (recommended), or
   accepted that a type-filter interaction drops both gates for now?
8. **Isolation in the near endpoint / a debug overlay** — wanted
   follow-ups, or leave the value tile-only?
