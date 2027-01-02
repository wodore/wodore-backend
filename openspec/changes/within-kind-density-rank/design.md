# Design: within-kind-density-rank

## Context

Everything below was read in code on `main` at `41a9d94d74` (PR #632) and
measured on this lane's database `docs_openspec_within_kind_density_rank`
(a `wodore_template` clone made 2026-12-31: 441,940 public + active
geoplaces, last place `modified` 2026-09-03 — a September data state, so
counts are indicative, production carries more places). The clone is at
`geometries.0049` — 27 migrations behind (no `kind_id`, none of the
0076–0078 functions, none of 0069's geography index) — so the tile
function was read, and the isolation stage of D4 was **prototyped as a
standalone mirror of 0078's raw path** (`_work/dr-probe/knn_*.py`) on
that data, with the 0069 geography GiST index created lane-locally (it
exists in every environment at or past 0069). Every number about places
comes from a Python port of the gates over the snapshot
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
  byte-identical; migration 0077). **Cluster features never carry
  opt-in properties** (0077's rule: `NULL::int AS elevation` in the
  `clustered_features` CTE). The DB tile cache keys on
  `md5(query_params::text || cache_version)` — the injected `?v=` is a
  query parameter for Martin, so a version change rotates the DB cache
  with the CDN and browser caches (openspec `tile-asset-versioning`).
  The POI tile URLs pass `cache_ttl_days=1`.
* `geoplaces_cluster_membership` / `geoplaces_cluster_grid_size`: the
  count-sync invariant (openspec `geoplaces-near`, pinned by
  `tests/apps/geometries/test_geoplaces_near.py::TestClusterCountSync`).
  `is_clustered` is a function of `(z, cluster_max_zoom,
  importance_threshold, importance, grid)` only. The grid is
  `cluster_radius_m × 2^(cluster_ref_zoom − z)` (interpolating to 50 m
  across the transition band, 0 beyond it), never below 50 m.
* Spatial indexes on `geometries_geoplace` (the stage of D4 reads one of
  them): the geometry GiST on `location` (`geoplaces_location_gist_idx`,
  the model's `spatial_index=True`), the partial geometry GiST
  `geoplaces_location_active_public_gist_idx` (0038), and the partial
  **geography** GiST `geoplaces_location_geography_gist_idx` on
  `geography(location) WHERE is_public AND is_active` (0069, built for
  the nearby/radius query). The query's `is_public = true AND is_active
  = true` matches the partial predicates verbatim.
* `basemaps.tile_assets.VERSIONED_TILE_SOURCES["geoplaces"]`: `revision:
  2` (bumped by 0078 for a function-body change), `deps` over the five
  tables the function joins, `visible` = the count of `is_active AND
  is_public` geoplaces — "#632 made the version hash include the
  visible-row count". A function-body change rotates through `revision`
  only.
* `seed_lib`: the two POI overlay templates (`poi-overlay` full/subset)
  and the presence template (`poi-presence`), the tile URL template
  (`POI_TILE_URL_TEMPLATE`: `category_tree`, `fields=color,…,elevation`,
  `max_label_zoom`, `cluster_max_zoom`, `cache_ttl_days=1`, then the
  `tile_extra_params` binding), the bindings (`POI_BINDINGS`,
  `poi_presence_bindings` — the presence row copies the overlay's tile-URL
  bindings through `POI_TILE_BINDING_KEYS` so both request identical
  tiles), the gates (`importance_gate`, `gated_filter`, `ungated_filter`,
  `PresenceBand.filter/plate_filter`), the sort key (`_poi_sort_key`:
  `-(importance × 10 + 5 when named)`; `_cluster_sort_key` is its second
  operand), the hover plate (`_overlay_hover_plate` composes the raw
  layer's filter), the twin (`_selected_icon_twin`, filter
  `matches_nothing`, manifest filter = the ungated one).
* `FORWARDABLE_CLUSTER_PARAMS` (`importance_threshold`, `cluster_max_zoom`,
  `cluster_radius_m`, `cluster_ref_zoom`): the only parameters
  `tile_extra_params` may set today — a clicked cluster's members are
  fetched by `GET /v1/geoplaces/near` with exactly these, so a
  cluster-shaping value the frontend does not forward would desync the
  click from the tiles (design D6 of `map-style-templates`; pinned by
  `test_seeded_tile_urls_name_only_forwarded_cluster_params`, whose
  non-cluster set is `category_tree`, `fields`, `max_label_zoom`,
  `cache_ttl_days`).
* The frontend readers of these documents (read-only):
  * the tile URL is served to MapLibre **as is** (`map-catalog-store.ts`
    `vectorSource.setTiles(resolvedTiles)`); the frontend never rewrites
    a tile URL's other parameters — the four forwarded ones are read off
    it (`clusterParamsFromTilesUrl`) only to query the near endpoint.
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

### Today's clustering already measures density — why it is too coarse to rank with

The owner's first question was whether the existing clustering does not
already provide this. It does provide a density signal — and the wrong
one for a *rank inside a kind*:

* **It is a count per CELL, identical for every member.** A cluster
  feature carries `count` = the same-`category_identifier` places in its
  grid cell at the tile's zoom; every place in the cell shares that one
  number, so any gate on it admits a cell's places together. Measured
  (D1, policy A): with the cell = the tile one zoom below and a ceiling
  of 20 × 2^(z−14), Bern's eligible icons go **1 / 0 / 88 / 93** at
  z13–16 — whole cells flip at once, and the restaurant step the change
  is meant to remove (0 → 71) survives as 0 → 88. Counts saturate: Bern's
  old-town z14 cells hold 58–225 restaurants each, so no ceiling
  separates the fringe from the centre.
* **It is zoom- and request-dependent.** The grid is
  `cluster_radius_m × 2^(cluster_ref_zoom − z)`, a function of the
  overlay's bindings and the zoom; the same place sits in a 5 km cell at
  z8, a 50 m cell at z12 and in no cell at all on the raw path (`count`
  is the constant 1 there). A count read at one zoom says nothing about
  the next, and the hybrid band changes the membership rule mid-way
  (`is_clustered` also depends on `importance_threshold`).
* **It is per leaf kind, not per family.** Clusters group by
  `category_identifier`; a restaurant's cell count is its *kind's*
  count (a pizzeria's colleagues are other pizzerias), while the frames'
  carpet is cross-kind within the family (D2).
* **It has no halo.** A cell at a tile border is aggregated from the
  tile's rows only; its count depends on which tile draws it.

The isolation distance is the continuous quantity behind that count: per
place, independent of zoom, request and tile borders (given the halo of
D4), one integer. That is what the style compares with a ladder, and what
the sort key can rank.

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
  through the CI `map-style-spec` job (tasks 1.6 and 1.12).
* **Snapshot measurements** (the probe the tasks commit): scipy `cKDTree`
  over local metres; isolation among drawable places per family; tile-cell
  counts; per-frame eligible counts. Numbers in D1–D3.
* **The isolation stage measured in the tile function** (2027-01, the
  prototype of D4): a standalone mirror of 0078's raw path per tile and
  family, the stage appended in several formulations, server-side
  `EXPLAIN (ANALYZE, BUFFERS)` execution time, p50 of 5 after a warm-up,
  on the shared dev postgres container (PostgreSQL 16.4 / PostGIS 3.5,
  `shared_buffers` 128 MB, `work_mem` 4 MB, host load average 8–11 on 20
  cores — "today" moved 2× between runs, so compare the increments within
  one table). Scripts and raw outputs are kept in the lane's `_work/
  dr-probe/` (`knn_micro*.out`, `knn_tile2.out`, `knn_halo_rows.out`).
  Calibration: the 0077 lane benchmark of openspec `add-geoplaces-near`
  recorded cold generations of 0.28 s (z11 raw), 0.24 s (z13 raw) and
  0.6 s (z8 hybrid) on the same box class. The numbers:

  | tile (family, floor) | emitted features | halo rows | places the halo reads | today | + per-feature index kNN (C) | + halo, filtered once (D) |
  | --- | --- | --- | --- | --- | --- | --- |
  | Bern z14 restaurant | 226 | 484 | 2,091 | 52 ms | +125 ms | +131 ms |
  | Bern z15 restaurant | 131 | 462 | 1,949 | 20 ms | +72 ms | +78 ms |
  | Zürich z14 restaurant | 539 | 1,077 | 3,682 | 279 ms | +276 ms | +688 ms |
  | Zürich z14 utilities (all at the cap) | 32 | 0 | 3,682 | 10 ms | +448 ms | +10 ms |
  | Zürich z14 tourism | 88 | 119 | 3,682 | 16 ms | +287 ms | +25 ms |
  | Zürich z12 restaurant (transition zone, clusters incl.) | 1,023 | 1,376 | 5,205 | 996 ms | +719 ms | +1,347 ms |
  | Kandersteg z12 restaurant | 17 | 19 | 139 | 1.4 ms | +5.5 ms | +3.4 ms |
  | Kandersteg z14 restaurant | 10 | 17 | 95 | 0.9 ms | +3.5 ms | +0.9 ms |
  | Eyholz z12 tourism | 32 | 28 | 331 | 3.7 ms | +21 ms | +1.8 ms |

  "Halo rows" = the family's places with `importance ≥ floor` in the tile
  bbox expanded by 3 km; "places the halo reads" = every visible place
  in that box (what the bbox index scan returns before the family and
  floor filters). Per-feature findings (`knn_micro*.out`):

  * the existing geography GiST (0069) serves an **ordered kNN scan and
    a distance bound on one index** — `Index Cond: geography(location)
    && _st_expand(…)` plus `Order By: geography(location) <-> …` — so a
    per-feature kNN bounded by the cap is an index path, not a scan;
  * its cost is ≈ 0.5 ms per feature in the densest variant measured
    (a metric expression index `gist(ST_Transform(location, 3857))`,
    built lane-locally and dropped, plus the family resolved through its
    category ids) and 1.4–2 ms with the existing indexes and the
    function's own family filter; a **lonely place in a dense area**
    (utilities in Zürich: no drawable colleague within 3 km) costs
    **14–63 ms**, because the scan must visit every visible place within
    the cap and probe each for its family (≈ 7–20 µs per probe — the
    category filter's `slug = ANY(param)` estimates one row and plans as
    nested loops, the 0077 trap);
  * a tile-halo **box** as the bound of the ordered scan is 3–6× dearer
    than the cap disc (the nearest twenty are inside the disc either
    way); an **unbounded** kNN is a full scan (0.3–0.7 s per feature) —
    the bound is mandatory;
  * evaluating the family filter **once per halo row** instead of once
    per candidate per feature removes the lonely-case penalty entirely:
    the stage becomes ≈ 10–20 ms (the halo scan) plus ≈ 1.2 µs per
    (emitted feature × halo row) — the "halo, filtered once" column;
  * the same values came out of every formulation (asserted per tile).

## Goals / Non-Goals

**Goals**

* A visibility order WITHIN a kind that does not depend on `importance`:
  isolated places draw before crowded ones, at every zoom.
* Villages show their drawable places from the family's floor; cities stay
  near the advisor's targets WITHOUT hiding whole kinds — no kind-wide
  holes, no 0 → 72 steps.
* No new field on `GeoPlace`, no import step, no command: the value is
  computed where it is served, always current, for the family that asks
  (owner direction 2027-01).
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
* An isolation value on cluster features (inert for every reader, and the
  costliest case of the stage — D5), a family index or a stored family
  tag (a field by another name).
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
  from the centre. This is the quantity today's clustering carries (see
  Context): a per-cell, per-zoom, per-tile count, not a per-place rank.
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
build the presence importance clauses AND the `isolation_floor` value each
family's tile URL carries (D4), so the set the stage measures is exactly
the set the presence admits. An overlay row MAY admit a lower importance
than the floor through its own `raw_filter` (today's overlay floor of 45
keeps fast food in the overlay) — the floor decides who COUNTS as a
neighbour, the bindings decide who draws. Accommodations, huts and transit
are neither measured nor counted (non-goal; extendable by adding their
floors).

**The family is the request's own category filter.** In the tile function
"same family" needs no definition of its own: the neighbours are the
places the *same tile request* admits — its `category_tree` / `categories`
/ `categories_all` filters, verbatim — with the floor on top. Every
seeded overlay and presence row requests exactly one family root. A place
that belongs to two families (a mountain restaurant that is also a
tourism feature) is therefore measured against the family of the layer
that asks — right in each family's tile. A request without a category
filter measures against every POI (cross-family); no seeded style makes
one. (A stored column could hold one value per place; the round-one probe
assigned each place its first family by a fixed priority — an ambiguity
the stored design carried silently.)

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
  towns. In D4 the cap is also the search radius and the halo width.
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

### D4 — Where it is computed: in the tile function, per tile build — no new field

**Options**

* **A. A stored column, refreshed by the OSM import and a command** (the
  round-one recommendation): `GeoPlace.isolation_m`, a cKDTree pass per
  family, `app geoplaces_isolation`.
* **B. A DB function / materialized view** the tile function joins.
* **C. A per-feature index kNN inside the tile function**: per emitted
  feature, `ORDER BY geography(location) <-> feature` on the GiST index,
  bounded by the cap, the family filter applied per candidate.
* **D. The tile's halo, filtered once, ranked per feature (recommended).**
  Per tile build, one indexed scan of the tile bbox expanded by the cap
  ("the halo"), its rows filtered by the request's family and the floor
  once; then, per emitted feature, the distance of the 20th nearest halo
  row inside the cap — `LEAST(d20, 3000)`.

**What the measurements say** (Tooling facts, "The isolation stage
measured in the tile function"):

* **C is dearest for the sparse families.** Every feature pays one
  GiST descent plus a family probe per visited candidate:
  ≈ 0.5–2 ms while twenty colleagues sit nearby, and **14–63 ms for a
  lonely place in a dense area** — every visible place inside the cap is
  visited and probed. A Zürich z14 utilities tile (32 places, all at the
  cap) costs +0.45–1.1 s under C and +10 ms under D; tourism in the same
  tile +0.3–0.7 s under C and +25 ms under D; a rural tile 3–20 ms under
  C and 1–5 ms under D. C wins only in the densest family of the densest
  tile (Zürich z14 restaurant: +0.28 s against +0.69 s).
* **D's cost is predictable**: ≈ 10–20 ms (the halo scan: one bbox read
  of 95–5,205 visible places, filtered once) plus ≈ 1.2 µs per (emitted
  feature × halo row). The halo rows are the family's drawable places
  near the tile — 0–119 for a sparse family or a village, 462–1,376 for
  restaurants around Bern and Zürich — so the stage is free where there
  is nothing to rank and bounded where there is: +0.13 s for Bern z14
  restaurants (226 features × 484 rows), +0.69 s for Zürich z14 (539 ×
  1,077), the densest tile measured. All of it is paid **once per tile
  per cache period** (`cache_ttl_days=1` in the DB, 7 days at the CDN).
* **A pays nothing at tile time** and was rejected for everything around
  the tile: a nullable column, a command, an import step, an admin field,
  a `modified`-rotation rule, values that go stale between imports, one
  family per place (D2).
* **B is A with the recompute in SQL**: a self-join within 3 km over 391k
  places is tens of millions of pairs and minutes of window functions.

**A against D**

| | A — stored field, refreshed by the import | D — computed in the tile function |
| --- | --- | --- |
| build cost | none at tile time; seconds offline per recompute | ≈ 10–20 ms + 1.2 µs × (features × halo rows) per COLD tile — +0.13 s Bern z14 restaurant, +0.69 s Zürich z14 (densest measured), +10–25 ms a sparse family in that tile, +1–5 ms rural; once per tile per day |
| freshness | stale between imports — a new place reads isolated until the next recompute, a deleted place leaves its neighbours' values stale | current at every cold build; an import is reflected on the next cold tile |
| schema / import work | a migration (column), a command, an import step, an admin field, the `modified` rule | one function-body migration and the `revision` bump; no model, command, import or admin change |
| border behaviour | none — a property of the place | the halo (bbox + cap) makes the value tile-invariant; a short halo would read border places as isolated — a corner test pins it |
| a place in two families | one column: the value must pick one family | measured against the requesting family — right in each family's tile |
| testability | the command is pure Python (cKDTree); the tile function only projects a column | the stage is SQL — fixture tests of the function, an `EXPLAIN` pin of the halo's index, parity with the Python port on the fixture; a benchmark script measures it on real data |
| tuning k / cap / floor | k and cap: a recompute (seconds) that rotates every geoplaces `?v=` through `modified`; the floor: a recompute | k and cap: a function-body change (`revision`, cold once); the floor: a URL value — only that family's tiles go cold |

**Decision — option D**, for the owner's reasons (no field, no import
work, always fresh) and because its cost is bounded, measured and paid
once per tile per day. **A stays the documented fallback**: if the
staging benchmark (task 1.10) finds the dense-tile cost unacceptable in
production and the cheaper variants of that task do not close the gap, A
is a drop-in behind the same style contract (D6–D7 unchanged).

**The stage's contract**

* **Halo** = the tile envelope expanded by the cap (3,000 m) on every
  side. The expansion is done in 3857 by `cap / cos(lat)` with `lat` the
  tile's **highest** |latitude| — the Web-Mercator scale grows with
  latitude, so that is the widest expansion the tile needs and the halo
  is never shorter than the cap anywhere in it (it over-covers slightly
  toward the equator, which costs nothing). Every place within the cap
  of every feature of the tile lies inside it, so the 20th nearest is
  found from every tile that draws the place — **the value is
  tile-invariant**; a place just outside the halo can never be within the
  cap. One indexed bbox read on the geometry GiST (`location && halo`,
  the same prefilter the function already uses for the tile).
* **Neighbours** = the halo's public, active places that pass the
  request's own category filters (verbatim — the `sampled_pois` filter)
  and `importance >= isolation_floor`.
* **Per feature** (every emitted one — on the raw path after the
  `max_features` limit): the halo rows other than the place itself inside
  the feature's cap box, ordered by distance, 20th one taken, `LEAST(d20,
  3000)`; fewer than twenty inside the cap → the cap. Distances are the
  planar 3857 distance × cos(latitude of the feature) — within 0.3 % of
  the ellipsoidal distance (≤ 9 m at the cap, 1 m at 300 m), far below
  the integer resolution the ladders use.
* **`k = 20` and `cap = 3000`** are constants of the function body (the
  `5000.0` default radius precedent); `geometries.config.density` mirrors
  them for the Python port and the tests. **The floor is a request
  parameter**, `isolation_floor` (integer 0–100), because it is per
  family and data: it rides the tile URL through the existing
  `tile_extra_params` binding (D7).
* **Emitted** only when `fields` names `isolation_m` AND `isolation_floor`
  is set (D5); otherwise the stage does not run and the tile is
  byte-identical to today's.
* **Stage budget (the fallback).** A timer cannot bound one CTE of a
  single statement — `statement_timeout` is armed per top-level
  statement, not per SPI statement inside a function, and a per-step
  timer would need the feature set twice. The guard is therefore the
  workload the stage already knows: when `emitted features × halo rows`
  exceeds `ISOLATION_PAIR_BUDGET` (provisional 1,000,000 ≈ 1.2 s on the
  lane box; the benchmark sets it), the stage is skipped, the tile is
  built and cached WITHOUT the property, and a `WARNING` names the tile.
  Such a tile fails open — every place reads isolated, nothing is hidden
  by the gate (D6), the frame shows what today's floors admit — and the
  warning is the signal to raise the budget or take the early-out below.
  No tile of the benchmark set exceeds the provisional budget once
  clusters are left out (Zürich z12: 1.4 M pairs with them counted, ≈ 0.4 M
  for its graduated twins — D5).

**Cheaper variants left to the benchmark (task 1.10), not the contract**:
an early-out for obviously crowded places (twenty colleagues inside the
smallest stop any ladder uses — 250 m — make the exact value irrelevant
to the gate and the sort key; a count replaces the ranking for them) and
the per-feature index kNN (C) for dense families. Both keep the
contract's values wherever they differ; neither is adopted without a
measurement that says the simple form is too slow on staging.

**Implementation record (PR A, 2026-01 — the stage's final form, measured)**.
The owner's direction on the proposal was to try to improve the cold speed
of the halo form (+0.13 s Bern z14, +0.69 s Zürich z14 in the table above);
target ≤ 150 ms on the densest tile with correctness unchanged. What
shipped (`geometries.0079`, benchmark `scripts/benchmark/
poi_isolation_tiles.py`, September snapshot, fresh session per run, p50
of 20 interleaved runs):

| tile | features | halo rows | cross product (design D) | shipped stage |
| --- | --- | --- | --- | --- |
| Bern z14 restaurant | 226 | 483 | +0.43 … +0.87 s | **+83 … +95 ms** |
| Bern z15 restaurant | 131 | 462 | — | **+37 … +56 ms** |
| Zürich z14 restaurant (densest) | 539 | 1,075 | +0.43 … +0.87 s | **+111 … +134 ms** |
| Zürich z12 restaurant, transition zone (the overlay's URL: 418 graduated twins) | 418 | 1,376 | — | **+230 … +275 ms** |
| Zürich z14 utilities (lonely family in a dense tile) | 32 | 0 | — | **+18 … +42 ms** |
| Kandersteg z12 restaurant (rural) | 17 | 19 | — | **+15 … +40 ms** |

The cross product, the per-feature index kNN (design D4 option C — the
planner nests it over the halo, 0.7–5.7 s) and the count-based early-out
are the `--compare` arms; the shipped stage is exact (0 mismatches
against the cross product on every benchmark tile and against the Python
port on real data — `poi_density_frames.py --compare-tiles`, 0 differences
on Bern, Zürich, Kandersteg and Eyholz). Four changes got it there, all
contract-preserving:

1. **A grid, not a cross product.** The halo rows are bucketed into cells
   of 400 true metres (`ISOLATION_CELL_M`) and re-keyed under their own
   cell and the eight around it; a feature probes the hash ONCE and ranks
   only the block rows inside the guaranteed radius (one cell — every row
   within 400 true metres of a feature lies in its 3×3 block, so the 20th
   nearest of those IS the 20th nearest overall: exact). The grid is scaled
   by the HALO's highest latitude, which makes the guarantee hold for every
   halo row whatever the feature's own cosine. Features with fewer than
   twenty rows inside the radius (the fringe, villages, 30 % of the
   transition zone's twins) fall back to the whole halo inside the cap disc
   (the `sparse_pairs` branch). The per-pair arithmetic runs in Mercator
   units; the feature's cosine is applied to the 20th only.
2. **No join between CTEs.** The planner estimates every materialized CTE
   at one row and planned the stage's joins as nested loops that re-ran the
   sparse aggregate once per feature (539 ×, +0.8 s). The dense ids travel
   as one array (`= ANY`), the values as one `jsonb` map looked up per
   feature, the `max_features` limit is a window rank; `hcells` and
   `dense_ids` stay MATERIALIZED (an inlined `hcells` is nest-looped per
   feature: 5.2 M iterations).
3. **The family resolved once.** `category_tree_array` → a `subtree` CTE of
   category ids, the halo probing each bbox row's associations by place
   (`category_id IN (SELECT id FROM subtree)` — the same set as the
   verbatim `IN`, checked) instead of a hashed semi-join over the family's
   whole association table (60k rows for restaurants): −10 … −25 ms per
   halo. The halo's Mercator coordinates are the sphere formulas PROJ
   evaluates (no `ST_Transform` per row).
4. **The pair budget calibrated**: 1,000,000 was 92 % used by the densest
   transition tile the seeded URLs request and tripped by the same tile on
   the raw path (1,023 features, +0.5 s with the grid stage) — production
   carries more places than the snapshot, so a flip would have failed OPEN
   on exactly the densest city tiles. `PAIR_BUDGET` = 4,000,000: the worst
   cold tile ≈ +1.5 s (once per tile per cache period), the pathological
   shapes (an unfiltered request: every family, tens of millions of pairs)
   are still caught; `--guard` finds 0 WARNINGs on the frames' 1,800 tiles.

The transition zone (z12–13) is the costliest band — its twins are the
notable places of the whole agglomeration, 30 % of them sparse — and the
next lever if it ever matters is a second grid block (cells of 800 m)
before the whole-halo fallback; not taken: +0.25 s once per tile per day.

### D5 — Tile projection: opt-in, both raw paths, never clusters, membership untouched

* `fields` naming `isolation_m` with `isolation_floor` set turns the
  stage on (the `elevation` rule): raw-path features and the clustered
  path's graduated twin carry it; **no cluster feature does** — 0077's
  rule for opt-in properties. On every tile that did not ask, the stage
  is skipped and the tile stays byte-identical; the URL of an opted-in
  row is its own tile-cache namespace (`cache_key = md5(query_params::text
  || cache_version)`).
* **Why clusters carry nothing.** The gate is never on a cluster layer
  (D6, invariant 4) and the cluster sort key is fixed, so nothing reads
  the property there — and at `z <= cluster_max_zoom` every emitted
  feature is a cluster (grid cells × kinds: up to ~1,000 per tile per
  family), which under the halo form multiplies the stage's cost by the
  cluster count at exactly the zooms where it is highest, for inert data
  (Zürich z12: 1.4 M pairs with clusters, ≈ 0.4 M without). The owner
  direction had "cluster features carry the isolation of their most
  important member"; it was measured out and the elevation rule stands.
  A cluster's members carry their own values in the twin they graduate
  into.
* `geoplaces_cluster_membership` and `geoplaces_cluster_grid_size` are
  **not modified**: `is_clustered` depends on nothing new, every cluster
  feature's `count` still equals the near endpoint's — the sync invariant
  holds by construction and the existing sweep (`TestClusterCountSync`)
  runs unchanged.
* **No value is ever NULL on an opted-in tile**: the stage yields the cap
  for a lonely place, and a tile that lost the stage to the budget has
  no property at all, which every read coalesces to the cap (Tooling
  facts) — the same fail-open direction, never a hidden place.
* A gated place vanishes (the style-filter semantics of D6 option A in
  `map-style-templates`), it does not "stay clustered": a server-side
  `min_isolation` tile parameter would have to be applied inside the
  membership helper and forwarded on cluster clicks — out of scope.
* `/v1/geoplaces/near` is unchanged (it never needs the floor: isolation
  shapes no cluster); an opt-in near field is a possible follow-up, not
  needed.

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
4. **Never on cluster layers** (clusters always draw and — like every
   opt-in property — carry no `isolation_m`); the hover plate inherits it
   with the raw filter (`_overlay_hover_plate` copies the raw layer's
   filter — the plate exists exactly where the icon draws).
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

### D7 — Bindings and seed data: four hooks, disabled

* `tile_extra_fields` (type `string`, default `""`) on both overlay
  schemas and the presence schema: appended to the tile URL's `fields`
  list (`…&fields=…,elevation{{layer.tile_extra_fields}}`). Validation
  mirrors `tile_extra_params_problem`: empty or comma-prefixed tokens from
  the allowlist (`isolation_m`), each once, none already in the template's
  list; `MapLayer.clean()`, `MapStyleTemplate.clean()` and the seed gate
  reject anything else. `POI_TILE_BINDING_KEYS` gains it, so a presence
  row copies the overlay's value and the two tile URLs stay identical —
  the shared tile cache of D5 in `map-style-templates` is preserved.
* **The floor rides `tile_extra_params`** (`&importance_threshold=60&
  isolation_floor=48`): the binding exists, is appended to the URL, and
  already validates integers. Its rule — only the four forwarded cluster
  parameters — exists so that a clicked cluster's members are fetched
  with the same cluster configuration; `isolation_floor` shapes no
  cluster (the membership helper never reads it), the frontend serves the
  tile URL to MapLibre as it is, and the near endpoint needs none of it.
  So the rule gains **one non-cluster parameter**: `isolation_floor`, an
  integer 0–100, the only `tile_extra_params` name outside
  `FORWARDABLE_CLUSTER_PARAMS`; the seed test's non-cluster set gains it.
  No frontend change.
* `sort_key` (type `json`, default today's key) on the full overlay schema
  and the presence schema; the subset schema has no sort key (not in the
  whitelist).
* The density clause lives inside the existing `raw_filter` / `*_filter`
  bindings (and `raw_plate_filter` / `*_plate_filter` stay the ungated
  forms — the seed derives them with `ungated_filter`).
* **Seed gate, new rule:** a bound filter or `sort_key` that reads
  `isolation_m` requires BOTH `tile_extra_fields` to name it and
  `tile_extra_params` to set `isolation_floor` on the same row —
  otherwise the tile carries no property, the gate passes everything
  (fail-open) and the key is inert, silently. The seed fails naming the
  row and the missing piece; `MapLayer.clean()` rejects the same
  combinations. The field without a reader, and the floor without the
  field, are accepted (harmless).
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
  → 3 with migration 0079 and its tile-cache purge — the 0078 precedent.
  The opted-in URLs are a new namespace already (the `fields` value
  changes); the bump is the explicit, documented contract for "the
  function computes something new" and costs one cold CDN pass. Changing
  the pair budget or k / cap is a function-body change too.
* **The floor is part of the URL**, so a floor change (a seed edit, the
  admin) is a new tile-cache namespace for that family only — nothing
  rotates for the other families, and no data aggregate moves.
* **Data:** nothing new to rotate. The stage reads places at build time,
  so an import is reflected on the next cold build of every affected
  tile through the existing aggregates (count, `max(modified)`, the
  visible count) exactly as today.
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

1. **PR A — mechanism, behaviour-neutral.** Migration 0079 (the stage in
   `get_geoplaces_for_tiles`, opt-in through `fields` + `isolation_floor`,
   the pair budget; tile-cache purge), the `revision` bump, the config
   module, the two bindings and the tokens (defaults = today), the
   `isolation_floor` parameter and its validation, `density_gate()` / the
   sort-key builder, the seed gate rule, the committed density-gated
   sample, the tests, the frame script and the tile benchmark. Runbook:
   `migrate` → `map_seed` (no-op for untouched rows; new tokens reach
   untouched templates). **No backfill, no command.**
2. **PR B — the flip, one family first.** Seed data for `restaurant`
   (presence z14 floor, floor 48, the ladders, `tile_extra_fields` +
   `isolation_floor=48`, `sort_key`) → staging frames (Bern, Zürich,
   Kandersteg, Eyholz at z13–16, before/after) and the tile benchmark on
   staging data → thresholds tuned in the admin (A/B against a second
   overlay row is not possible; the A/B is before/after on frames and the
   admin's immediate revert) → the other nine families, their overlays
   and presence rows flipped together (same URL, same cache) → parity
   fixtures regenerated → production. The frontend needs nothing; the
   filter-composition PR is recommended before or with PR B (D6).
3. **Rollback:** rebind the previous `raw_filter` / `*_filter` /
   `sort_key` / `tile_extra_fields` / `tile_extra_params` values in the
   admin (immediate, no deploy) or re-seed the previous release's data
   (`map_seed` reclaims untouched rows; `--force-styles` for customized
   ones); the stage is harmless when nothing requests it; `migrate
   geometries 0078` from a one-off job restores the previous function
   bodies and purges — there is no column to drop.

## Risks / Trade-offs

- [The stage slows cold tiles] → measured (D4): ≈ 10–20 ms + 1.2 µs per
  pair, once per tile per day — +0.13 s for a Bern z14 restaurant tile,
  +0.69 s for the densest tile measured (Zürich z14), +1–25 ms for
  sparse families and villages; today's cold generations on the same box
  class are 0.24–0.6 s (0077 benchmark). The staging benchmark (task
  1.10) decides; the early-out and the per-feature kNN are the measured
  levers; A is the fallback.
- [A tile beyond the pair budget loses the gate] → it is built and cached
  without the property, so every place reads isolated: fail-open, never a
  hidden place, the frame shows the floors only; a WARNING names the
  tile; the budget is tuned from the benchmark's warning count.
- [The planner picks a nested-loop plan for the stage] → the category
  filter's `slug = ANY(param)` estimates one row (the 0077 trap); the
  halo applies it once per halo row as a plain WHERE on a base-table scan,
  and a test pins the halo's plan (`Index Scan … location && halo`, the
  semi-join's strategy) on the fixture the way `TestClusterCountSync`
  pins the helper.
- [The halo under-covers] → the expansion uses the tile's highest
  |latitude|, so it is never shorter than the cap, and the corner test
  places a place at exactly the cap from a tile corner; the halo's cost
  grows with the square of its width, so it is never widened beyond the
  cap.
- [Distances are planar × cos(latitude)] → within 0.3 % of the
  ellipsoidal distance; the Python port (the frame script) uses the same
  definition and a parity test compares both on the fixture.
- [A multi-family place has two values] → by design: each family's tile
  measures against its own family (D2); the near endpoint and the API
  are unaffected.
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
- [Two families' rows diverge (`tile_extra_fields` or the floor on the
  presence, not the overlay)] → the URL equality is pinned (`Presence
  tile URL equals the overlay's`) and the seed copies both bindings with
  the other tile-URL keys; the seed gate names a row whose filter reads
  the field the URL does not carry.
- [A null property reaches a filter] → the stage yields the cap, never
  NULL; filter and sort key coalesce too; a test pins that every raw
  feature and twin of an opted-in tile carries the property.
- [Importance floors let lower-importance kinds draw (fast food at 45)]
  → the floors are the families' last non-zero presence bars (48 / 50):
  fast food stays out of the presence and of the neighbour count; the
  overlay rows may keep their 45 floor (fast food in the overlay, as
  today) through their own binding. An owner decision recorded in the
  seed data.
- [Migration 0079 re-creates the function body] → the 0076/0078
  precedent: one statement per `RunSQL`, the pre-0079 body as reverse
  SQL, the cache purged before and after; the membership helper is not
  re-created.
- [Customized templates miss the two tokens] → reported by the seed, as
  every customized row is; re-apply by hand (runbook).

## Migration Plan

1. **PR A** — `migrate` (function body, purge, `revision` 2 → 3) →
   `map_seed`. Verify on staging: every POI document equals the parity
   fixture; the geoplaces `?v=` rotated once (revision); an opted-in tile
   carries `isolation_m` on raw features and transition twins only; a
   tile without the field is byte-identical to before; `/v1/geoplaces/near`
   counts still equal every cluster feature's; the tile benchmark (task
   1.10) recorded on staging data in the PR.
2. **PR B** — `map_seed` (data). Verify: the frames of D3 on staging
   (screenshots + eligible counts per family per zoom, before/after);
   `dump_map_styles` passes styl and the maplibre validator; a picked
   cluster member still reveals at the family's all-raw zoom; a selected
   place rings below its gate; the type filter's limitation unchanged;
   cold tile times of the flipped families within the budget (no
   `WARNING`s on the frames' tiles).
3. **Rollback** — D9.

## Open Questions

**Answered by the owner (2026-01, recorded at implementation — the
direction is binding; the rejected options are dropped above):** same
FAMILY, drawable places (1); accommodations and transit do not count as
neighbours; k = 20 and the 3,000 m cap, also the halo width (2); ladder B
as the starting point, tuned per family on staging in PR B (3); the kind
floors as proposed (4); the restaurant presence floor moves z15 → z14 in
PR B (5); health facilities keep their importance ladder, no density
clause (6); the frontend filter-composition PR before or with PR B,
recommended (7); the cold-tile cost target ≤ 150 ms on the densest tile —
met (above), the pair budget calibrated by the benchmark to 4,000,000 (8);
clusters carry nothing (9); the near-endpoint field and a debug overlay are
follow-ups (10). The on-the-fly computation (design D4 option D) is the
approved option; the stored column stays the documented fallback.


1. **"Like" set** — same family, drawable places (recommended), or the
   same kind (a café not crowded by restaurants)? And should
   accommodations and transit count as neighbours of the ten families
   (they do not today — D2)?
2. **k and cap** — 20 and 3,000 m (recommended; measured), or a smaller k
   with a smaller cap for a more "frame-relative" measure? (Both are
   constants of the function body; the cap is also the halo width.)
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
8. **The cold-tile cost of the stage** — is ≈ +0.1–0.7 s per cold city
   tile of a dense family (once per tile per day; D4) acceptable, or
   should the benchmark's early-out be adopted from the start? And the
   pair budget (provisional 1,000,000)?
9. **Clusters carry nothing** (the elevation rule) rather than their
   anchor's value, as measured (D5) — agreed?
10. **Isolation in the near endpoint / a debug overlay** — wanted
    follow-ups, or leave the value tile-only?
