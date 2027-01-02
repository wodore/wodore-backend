# Proposal: within-kind-density-rank

## Why

PR #632 gates POI visibility by zoom floors plus a zoom × importance bar per
family (openspec `map-style-templates`, D6). `importance` is quantized per
KIND — it is the kind's OSM range plus a handful of tag bonuses, computed
once at import — so the bar separates kinds (a hospital at 75 from a doctor
at 48, a restaurant from a fast-food counter at ≤ 45) but cannot rank
places WITHIN a kind, and a mountain restaurant shares its floor with a
city one. Measured on the lane snapshot (441,940 public + active places,
last place modified 2026-09-03): 16,044 of 56,236 restaurants sit at
exactly 60 and 9,793 at exactly 45; 13 reach 65 or more; the median is 48,
the 90th percentile 60. Groceries have a mass of 8,389 places at exactly
50. Within a kind there is nothing to threshold.

The consequence is the owner report of 2026-12-27: in cities the z15 frame
could only be trimmed by RAISING bars, which removes whole kinds —
restaurants are 0 at z15 (bar 65, nobody reaches it) and 72 eligible icons
at z16 (bar 50), a visible step — while villages look empty at z14–15
under the same bars (Kandersteg z14: the station and a few hotels; three
eligible presence icons). D6 named the missing tool "kind-level prominence
/ option C", and the UX advisor recommended "a backend density rank per
grid cell (Mapbox `filterrank` style, 1–5 per cell) or an isolation bonus
in importance".

The owner's direction on the first proposal (2027-01) was to keep it
simple: reuse what the clustering already computes if possible, compute
the value inside the Martin tile function on the fly **without a new
field**, and answer the performance question. Today's clustering does
carry a density signal — a `count` per grid cell at the tile's zoom — but
it is too coarse to rank with: one number per cell shared by every member
(whole cells flip: Bern's eligible icons go 1 / 0 / 88 / 93 at z13–16
under a cell-count gate, the restaurant step surviving as 0 → 88), a
number that changes with the zoom and the overlay's cluster bindings, per
leaf kind rather than per family, aggregated without a halo (design D1
and Context). The continuous quantity behind it is the isolation distance
of each place.

## What Changes

- **A per-place isolation value, `isolation_m`.** The distance in metres
  from a POI to the 20th nearest *drawable* place of its own family
  (drawable = public, active, importance ≥ the family's kind floor — the
  places that can ever be drawn), capped at 3,000 m. It is the continuous
  quantity behind the "density rank": a village restaurant's 20th
  colleague is 3 km away, a Bern old-town restaurant's is 333 m away.
- **Computed in the tile function, per tile build — no new field, no
  import step, no command.** When a tile asks for the value,
  `get_geoplaces_for_tiles` reads the tile's **halo** (the tile bbox
  expanded by the cap) once, filtered by the request's own family filter
  and the floor, and gives every emitted feature the distance of the 20th
  nearest halo row inside the cap, `LEAST(d20, 3000)`. The halo makes the
  value tile-invariant (a border place is never falsely isolated); the
  family is the family of the layer that asks, so a place that belongs to
  two families is right in each family's tile. Measured on the lane
  snapshot, the stage costs ≈ 10–20 ms plus ≈ 1.2 µs per (emitted feature
  × halo row) per COLD tile — +0.13 s for a Bern z14 restaurant tile, +0.7
  s for the densest tile measured (Zürich z14), +1–25 ms for sparse
  families and villages — paid once per tile per day (`cache_ttl_days=1`
  in the DB, 7 days at the CDN). A workload guard skips the stage (and
  the tile is built and cached without the property, with a `WARNING`)
  when features × halo rows exceeds a budget; such a tile fails open —
  nothing is hidden.
- **An opt-in tile property.** The tile function emits `isolation_m` when
  — and only when — `fields` names it and the request carries the
  family's floor (`isolation_floor`, a tile-URL value): raw features and
  the transition zone's graduated twin, never cluster features (the
  `elevation` rule; no cluster layer reads it, and at clustered zooms
  every emitted feature is a cluster). `geoplaces_cluster_membership` is
  not touched, so the cluster-count sync invariant of openspec
  `geoplaces-near` holds by construction.
  `VERSIONED_TILE_SOURCES["geoplaces"]["revision"]` is bumped for the new
  function body (cold once).
- **A density gate beside the importance gate — data, not code.** A raw
  or band filter gains one top-level clause,
  `[">=", ["coalesce", ["get", "isolation_m"], 3000], ["step", ["zoom"],
  1600, 13, 1000, 14, 600, 15, 300, 16, 0]]`: a place draws at a zoom once
  its 20th drawable colleague is farther than the zoom's threshold. The
  importance ladders relax to the family's kind floor, so no kind-wide
  holes remain (restaurants reappear in cities at z14–15 by isolation;
  villages show everything drawable from the family's floor). Both the
  floors and the thresholds are per-family seed data.
- **Isolation breaks ties in the sort key.** `-(importance × 10 + 2 × (5 −
  rank) + 5 when named)`, rank 1–5 quantized from `isolation_m` — within
  a kind the more isolated place wins a collision. A binding
  (`sort_key`, default today's key); cluster layers keep their key.
- **Four hooks ship disabled**: `tile_extra_fields` (appends
  `,isolation_m` to the tile URL's `fields`), the floor in the existing
  `tile_extra_params` (`&isolation_floor=48`), `sort_key`, and the density
  clause itself inside the existing `raw_filter` / `*_filter` bindings.
  The seeded documents stay equal to today's until a data-only flip.
- **No frontend change.** The density clause is a top-level zoom clause,
  so the frontend's twin mirror and the backend's `ungated_filter` drop it
  for plates and twins; its `step` ends at the family's all-raw zoom, so
  `memberRevealZoom` is unchanged; `poi.icon_scale` is untouched; the
  subset profile keeps its static filter. The frontend serves tile URLs
  as they are (its four forwarded cluster parameters go to the near
  endpoint only), so the floor parameter needs nothing from it. The
  pre-existing type-filter limitation (it replaces authored filters) now
  also drops the density gate — the frontend filter-composition PR
  becomes more urgent.
- **Not a breaking API change.** `/v1/map/layers` and the style endpoints
  keep their shape; map payloads are schema-free. No API version.

## Capabilities

### New Capabilities

- `poi-density-rank`: the isolation value (definition, the halo and the
  family-of-the-request rule, the "missing property reads isolated" rule),
  its opt-in tile projection computed per tile build, the stage's workload
  guard, the density gate grammar and its invariants (all-raw zoom, never
  on cluster layers, non-increasing ladders, plates and twins ungated),
  the sort-key rank, the seed gate that ties filter, sort key, tile field
  and floor together, versioning and the staged data-only rollout.

### Modified Capabilities

- `map-style-templates`: *Shared POI overlay templates* and *Shared POI
  presence template* — the tile URL gains the optional `tile_extra_fields`
  binding after `tile_extra_params` (presence rows bind the same value as
  the overlay, so the two URLs stay identical and share the tile cache);
  the raw and icon layers' `symbol-sort-key` become the `sort_key`
  binding (default today's key); *Optional importance gate* — beside the
  importance gate a filter MAY carry the density clause;
  `tile_extra_params` MAY additionally carry the one non-cluster parameter
  `isolation_floor`; the seed gate rejects a filter or sort key that reads
  `isolation_m` while the row does not request the field and set the
  floor; and a committed density-gated sample keeps both CI validators
  honest.

## Impact

- `server/apps/geometries/config/density.py` (new) — the one home of
  `FAMILY_FLOORS` (the value each family's presence importance clause and
  `isolation_floor` binding carry), the mirrors of the function's `K = 20`
  / `CAP_M = 3000` / pair budget for the Python port and the tests;
  `seed_lib` imports the floors, so the drawable set the stage measures is
  exactly the set the presence admits (an overlay row may admit a lower
  importance through its own binding).
- `server/apps/geometries/migrations/0079_tile_isolation_stage.py` —
  `get_geoplaces_for_tiles` gains the stage: `need_isolation := 'isolation_m'
  = ANY(fields_array) AND isolation_floor IS NOT NULL`; the halo scan
  (tile bbox expanded by the cap, the request's category filters, the
  floor) as a `MATERIALIZED` CTE on both paths; per emitted feature (raw
  path after the feature limit; the clustered path's `NOT is_clustered`
  twin only) the 20th nearest halo row inside the cap, `LEAST(…, 3000)`;
  the pair guard with its `WARNING`; the pre-0079 function body is the
  reverse SQL; the tile cache is purged both ways (the 0078 precedent);
  `geoplaces_cluster_membership` / `geoplaces_cluster_grid_size` are not
  re-created; `basemaps.tile_assets` bumps the geoplaces `revision` 2 → 3;
  `tiles_view.py`'s docstring (query parameters, feature properties,
  changelog) documents `isolation_floor` and the property. **No model
  field, no command, no import step.**
- `server/apps/basemaps/seed_lib.py` — `tile_extra_fields` and `sort_key`
  in both template schemas (defaults keep the bound documents byte-equal
  to the parity fixtures), the tokens in the two overlay templates and the
  presence template, `density_gate()` next to `importance_gate()`,
  `POI_RANK_SORT_KEY` for the sort key, `isolation_floor` in the
  `tile_extra_params` validation (integer 0–100, the one non-cluster
  name), the proposed per-family floors and ladders as data (not bound
  until PR B); `poi_presence_bindings` copies `tile_extra_fields` with the
  other tile-URL bindings.
- `server/apps/basemaps/validation.py` / `models.py` — `tile_extra_fields`
  validation (the `tile_extra_params_problem` mirror: allowlist
  `isolation_m`, comma-prefixed, no duplicate, not already in the
  template's `fields`); the seed gate rule "a filter or sort key that
  reads `isolation_m` needs the field in the tile URL and the floor in
  `tile_extra_params`".
- Fixtures — `fixtures/styles/poi-overlay-density-sample--medium--full.json`
  (the restaurant overlay bound with the density gate, `isolation_floor=48`,
  parameter tokens resolved; both CI validators); the parity fixtures stay
  as they are until PR B regenerates them.
- Tests — `tests/apps/geometries/test_geoplaces_tile_function.py` (a
  `TestIsolationStage` class on the `poi_tree` fixture: opt-in; the village
  cap; the city value; boards do not crowd a museum; tile-invariance of a
  place on a tile corner; the transition twin carries it, clusters never;
  byte-identity without the field; the pair guard and its warning; the
  halo's plan uses the location GiST index; parity with the Python port;
  `TestClusterCountSync` and the graduation-threshold sweep once more with
  the field), `tests/apps/basemaps/test_poi_density_rank.py` (binding
  validation incl. `isolation_floor`, the seed gate, filter grammar through
  the `_matches` evaluator, ungated/twin contract, all-raw zoom equality,
  sort key, presence/overlay URL equality, the non-cluster parameter).
- Scripts — `scripts/benchmark/poi_density_frames.py` (the per-frame
  eligible counts this design quotes; its Python port of the isolation is
  the parity reference) and `scripts/benchmark/poi_isolation_tiles.py`
  (new, lane/staging, real data: cold tile time with and without the
  stage, p50/p95, the halo's rows, the plan's index, per benchmark tile).
- Frontend (`wodore-frontend-quasar`, read-only here): **no change
  required**. Follow-ups identified: compose authored filters when the
  type filter is applied (today both gates vanish after a type-filter
  interaction); optionally show isolation in a debug overlay.
- Cross-change sequencing — archive after `map-style-templates` and
  `add-geoplaces-near` (both complete, un-archived); the MODIFIED blocks
  here are supersets of their deltas.
