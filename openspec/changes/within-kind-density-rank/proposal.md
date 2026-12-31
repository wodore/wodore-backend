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

## What Changes

- **A per-place isolation value, `isolation_m`.** The distance in metres
  from a POI to the 20th nearest *drawable* place of its own family
  (drawable = public, active, importance ≥ the family's kind floor — the
  places that can ever be drawn), capped at 3,000 m. It is the continuous
  quantity behind the "density rank": a village restaurant's 20th
  colleague is 3 km away, a Bern old-town restaurant's is 333 m away.
- **Stored, not computed per tile.** `GeoPlace.isolation_m` (nullable
  smallint) is refreshed by the OSM import's last step and by a standalone
  command (`app geoplaces_isolation`); a recompute moves `modified` only
  on rows whose value changed, so the existing data aggregates rotate the
  tile `?v=`. A place without a value reads as isolated (never hidden by
  the new gate).
- **An opt-in tile property.** `get_geoplaces_for_tiles` emits
  `isolation_m` when — and only when — `fields` names it (the `elevation`
  precedent): raw features and the transition zone's graduated twin, never
  cluster features. `geoplaces_cluster_membership` is not touched, so the
  cluster-count sync invariant of openspec `geoplaces-near` holds by
  construction. `VERSIONED_TILE_SOURCES["geoplaces"]["revision"]` is
  bumped for the new function body.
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
- **Three bindings ship disabled**: `tile_extra_fields` (appends
  `,isolation_m` to the tile URL's `fields`), `sort_key`, and the density
  clause itself inside the existing `raw_filter` / `*_filter` bindings.
  The seeded documents stay equal to today's until a data-only flip.
- **No frontend change.** The density clause is a top-level zoom clause,
  so the frontend's twin mirror and the backend's `ungated_filter` drop it
  for plates and twins; its `step` ends at the family's all-raw zoom, so
  `memberRevealZoom` is unchanged; `poi.icon_scale` is untouched; the
  subset profile keeps its static filter. The pre-existing type-filter
  limitation (it replaces authored filters) now also drops the density
  gate — the frontend filter-composition PR becomes more urgent.
- **Not a breaking API change.** `/v1/map/layers` and the style endpoints
  keep their shape; map payloads are schema-free. No API version.

## Capabilities

### New Capabilities

- `poi-density-rank`: the isolation value (definition, storage, refresh,
  the "no value reads isolated" rule), its opt-in tile projection, the
  density gate grammar and its invariants (all-raw zoom, never on cluster
  layers, non-increasing ladders, plates and twins ungated), the sort-key
  rank, the seed gate that ties filter, sort key and tile field together,
  versioning and the staged data-only rollout.

### Modified Capabilities

- `map-style-templates`: *Shared POI overlay templates* and *Shared POI
  presence template* — the tile URL gains the optional `tile_extra_fields`
  binding after `tile_extra_params` (presence rows bind the same value as
  the overlay, so the two URLs stay identical and share the tile cache);
  the raw and icon layers' `symbol-sort-key` become the `sort_key`
  binding (default today's key); *Optional importance gate* — beside the
  importance gate a filter MAY carry the density clause, the seed gate
  rejects a filter or sort key that reads `isolation_m` while the tile URL
  does not request it, and a committed density-gated sample keeps both CI
  validators honest.

## Impact

- `server/apps/geometries/models/_geoplace.py` — `GeoPlace.isolation_m`;
  migration `geometries.0079` (nullable column; the previous image ignores
  it).
- `server/apps/geometries/config/density.py` (new) — the one home of
  `FAMILY_FLOORS`, `K = 20`, `RADIUS_M = 3000`; `seed_lib` imports the
  floors to build the presence importance clauses, so the drawable set the
  import measures is exactly the set the presence admits (an overlay row
  may admit a lower importance through its own binding).
- `server/apps/geometries/management/commands/geoplaces_isolation.py`
  (new) and the last step of `geoplaces_import_osm` — a cKDTree pass over
  the drawable places per family (seconds for 391k places), one bulk
  update that moves `modified` only on changed values.
- `server/apps/geometries/migrations/0080_tile_isolation_field.py` —
  `get_geoplaces_for_tiles` reads `gp.isolation_m` on both raw paths when
  `fields` names it (the membership helper is unchanged); tile-cache purge
  both ways (the 0078 precedent); `basemaps.tile_assets` bumps the
  geoplaces `revision` 2 → 3.
- `server/apps/basemaps/seed_lib.py` — `tile_extra_fields` and `sort_key`
  in both template schemas (defaults keep the bound documents byte-equal
  to the parity fixtures), the tokens in the two overlay templates and
  the presence template, `density_gate()` next to `importance_gate()`,
  `POI_DENSITY_RANK` for the sort key, the proposed per-family floors and
  ladders as data (not bound until PR B); `poi_presence_bindings` copies
  `tile_extra_fields` with the other tile-URL bindings.
- `server/apps/basemaps/validation.py` / `models.py` — `tile_extra_fields`
  validation (the `tile_extra_params_problem` mirror: allowlist
  `isolation_m`, comma-prefixed, no duplicate, not already in the
  template's `fields`); the seed gate rule "a filter or sort key that
  reads `isolation_m` needs the field in the tile URL".
- Fixtures — `fixtures/styles/poi-overlay-density-sample--medium--full.json`
  (the restaurant overlay bound with the density gate, parameter tokens
  resolved; both CI validators); the parity fixtures stay as they are
  until PR B regenerates them.
- Tests — `tests/apps/geometries/test_geoplaces_isolation.py` (the
  command: families, floors, cap, NULL, `modified` moves only on change),
  `test_geoplaces_tile_function.py` (opt-in field, byte-identity without,
  transition twin, never on clusters, cache namespace; the count-sync
  sweep unchanged), `tests/apps/basemaps/test_poi_density_rank.py`
  (binding validation, seed gate, filter grammar through the `_matches`
  evaluator, ungated/twin contract, all-raw zoom equality, sort key,
  presence/overlay URL equality, version rotation on a recompute).
- `scripts/benchmark/poi_density_frames.py` (lane-only, real data) — the
  per-frame eligible counts this design quotes; rerun on staging data
  before the flip.
- Frontend (`wodore-frontend-quasar`, read-only here): **no change
  required**. Follow-ups identified: compose authored filters when the
  type filter is applied (today both gates vanish after a type-filter
  interaction); optionally show isolation in a debug overlay.
- Cross-change sequencing — archive after `map-style-templates` and
  `add-geoplaces-near` (both complete, un-archived); the MODIFIED blocks
  here are supersets of their deltas.
