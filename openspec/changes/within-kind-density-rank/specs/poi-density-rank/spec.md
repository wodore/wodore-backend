# poi-density-rank Delta

## ADDED Requirements

### Requirement: Isolation of a POI

The system SHALL define an `isolation_m` value for every POI of a family:
the distance in metres from the place to the 20th nearest place of the
same family among that family's DRAWABLE places — public and active places
whose `importance` is at least the family's kind floor — capped at 3,000 m
(a place with fewer than twenty drawable colleagues within the cap carries
the cap). The POI families are the ten overlay families (restaurant,
health_and_emergency, outdoor_services, groceries, shopping, tourism,
services, finance, utilities, automotive). The value SHALL be computed by
the tile function at tile build time and SHALL NOT be stored on the place:
no model field, no import step, no management command. The neighbour count
(20), the cap (3,000 m) and the stage's pair budget SHALL be constants of
the function body, mirrored in one module (`geometries.config.density`)
that also holds the kind floors and that the basemaps seed reads to build
its presence importance clauses and each family's `isolation_floor` tile
value, so the set the value measures is exactly the set the presence
admits (an overlay row may admit a lower importance through its own
binding). The "same family" of a neighbour SHALL be the tile request's own
category filters — the neighbours are the places the same request admits —
so a place that belongs to two families is measured against the family of
the layer that asks.

#### Scenario: A village place is isolated

- **WHEN** the ten drawable restaurants of a village have no twentieth
  drawable colleague within 3 km
- **THEN** each carries `isolation_m = 3000` in the restaurant tiles

#### Scenario: A city place is crowded

- **WHEN** the twentieth drawable colleague of a restaurant lies 333 m
  away
- **THEN** the restaurant carries `isolation_m = 333`

#### Scenario: Invisible places do not crowd

- **WHEN** thirty information boards (importance below tourism's kind
  floor) surround a museum
- **THEN** the boards are not counted and the museum's value is its
  distance to the twentieth DRAWABLE tourism place

#### Scenario: A place in two families is measured twice

- **WHEN** a place belongs to the restaurant and the tourism families and
  is emitted in both families' tiles
- **THEN** it carries its value among restaurants in the restaurant tile
  and its value among tourism places in the tourism tile

#### Scenario: The search reaches the cap beyond the tile border

- **WHEN** a place lies on a tile corner and its twentieth drawable
  colleague lies just inside the cap beyond the corner
- **THEN** the halo (the tile bbox expanded by the cap on every side,
  never shorter than the cap anywhere in the tile) contains that
  colleague, and the place carries the same value from every tile that
  draws it

### Requirement: Opt-in tile projection

`get_geoplaces_for_tiles` SHALL emit `isolation_m` as a feature property
only when the request's `fields` names it AND the request carries an
integer `isolation_floor` (0–100): then every raw-path feature and every
graduated individual of the clustered path SHALL carry it and no cluster
feature SHALL (the `elevation` rule); a tile that does not qualify SHALL
be byte-identical to a tile served before this capability existed — the
stage SHALL NOT run for it. The stage SHALL read the tile's halo once per
build — one bbox scan on the place table's spatial index, filtered by
visibility, the floor and the request's category filters — and SHALL give
every emitted feature the distance of the 20th nearest halo row inside the
cap, computed from the halo rows only; a request naming the field without
a valid floor emits no property. Distances SHALL be metres (planar 3857
distance scaled by the cosine of the feature's latitude, within 0.3 % of
the ellipsoidal distance). `geoplaces_cluster_membership` and
`geoplaces_cluster_grid_size` SHALL be unchanged, so every cluster
feature's `count` still equals the near endpoint's count for its anchor.
Requesting the field SHALL be its own database tile-cache namespace, and
so SHALL every `isolation_floor` value. The change to the function body
SHALL ship with a bump of the geoplaces entry's explicit `revision` in
`VERSIONED_TILE_SOURCES` and a purge of the tile cache.

#### Scenario: Opt-in on the raw path

- **WHEN** a zoom above every family's transition zone is requested with
  `isolation_m` in `fields` and `isolation_floor=48`
- **THEN** every raw feature carries its value and the same tile requested
  without the field carries none

#### Scenario: The floor is required

- **WHEN** a tile is requested with `isolation_m` in `fields` but no
  `isolation_floor`, or a non-integer one
- **THEN** no feature carries the property and the tile equals one that
  never named the field

#### Scenario: Opt-in on the transition twin

- **WHEN** a zoom inside a family's transition zone is requested with the
  field and the floor
- **THEN** the graduated individuals carry it and the cluster features of
  the same tile do not

#### Scenario: The halo is one indexed scan

- **WHEN** the stage of an opted-in tile is planned
- **THEN** the halo's bbox filter is served by the place table's spatial
  index, and the category and floor filters are evaluated once per halo
  row, not once per candidate per feature

#### Scenario: Cluster counts still sync

- **WHEN** a tile is requested with the field and a cluster feature's
  anchor is queried on `GET /v1/geoplaces/near` with the tile's zoom and
  knobs
- **THEN** the endpoint's `count` equals the feature's `count` — the
  membership helper is untouched

#### Scenario: The field and the floor are cache namespaces

- **WHEN** the same tile is requested twice, once with and once without the
  field, or with two floors
- **THEN** distinct cache rows exist and each response is the one requested

#### Scenario: The revision rotates every geoplaces tile URL

- **WHEN** the migration that adds the stage is deployed
- **THEN** the geoplaces tile version changes once through the explicit
  `revision` bump, so no edge or browser keeps a tile from before the
  function change

### Requirement: Stage budget

The isolation stage SHALL be bounded: when the number of emitted features
that would carry the property times the number of halo rows exceeds the
pair budget, the stage SHALL be skipped for that tile, the tile SHALL be
built and cached without the property, and a `WARNING` naming the tile,
the two counts and the budget SHALL be logged. Such a tile SHALL fail open:
every place reads as isolated and nothing is hidden by the density gate.
The budget SHALL be a constant of the function body (a change rotates the
`revision`) and SHALL be calibrated by the tile benchmark.

#### Scenario: A tile past the budget fails open

- **WHEN** a tile's emitted features times its halo rows exceeds the pair
  budget
- **THEN** the tile is served without `isolation_m`, a warning names the
  tile, the tile is cached as served, and a density-gated layer admits
  every place of that tile from its floor

#### Scenario: A tile under the budget carries the property

- **WHEN** the same tile is requested with a floor that leaves fewer halo
  rows, under the budget
- **THEN** the stage runs, the features carry their values and no warning
  is logged

### Requirement: Density gate

The `raw_filter` of a POI overlay and a presence band's `*_filter` SHALL
be allowed to carry, beside the importance condition, one density clause —
a top-level child of the filter's `all`:
`[">=", ["coalesce", ["get", "isolation_m"], 3000], ["step", ["zoom"], T0,
z1, T1, …, zN, 0]]` — read as "the place draws from the first zoom at or
above the layer's floor at which its `isolation_m` is at least the
threshold". Such a filter SHALL obey the following: the thresholds are
non-increasing and the last output is 0; the last stop zoom equals the
family's all-raw zoom — the last stop of the importance ladder when the
filter has one — so the frontend's "all raw" zoom of the raw layer is
unchanged; the clause reads `zoom` only inside its `step` and is the only
place the filter reads `isolation_m`; every read of the property coalesces
to the cap; the layer requests the field and the floor through its tile
URL (see the seed gate); the clause appears on full-profile layers only
and never on a cluster layer. Selection plates, icon twins and their
published manifest filters SHALL be the filter without the clause (it is
zoom-dependent as a whole); a hover plate SHALL carry it, being its icon
layer's filter. The importance condition of a density-gated filter MAY be
the family's kind floor (a lower one on an overlay row).

#### Scenario: An isolated place draws from the floor

- **WHEN** a village restaurant (2,800 m) is evaluated against the
  overlay filter with the ladder `1600, 13, 1000, 14, 600, 15, 300, 16, 0`
- **THEN** it is admitted at every zoom of the layer

#### Scenario: A crowded place waits for its zoom

- **WHEN** an old-town restaurant (265 m) is evaluated against the same
  filter
- **THEN** it is admitted from z15, the fringe restaurant (800 m) from
  z13, and nothing is admitted below the raw floor

#### Scenario: A picked cluster member reveals at the family's zoom

- **WHEN** the frontend's all-raw zoom rule (the maximum last-stop zoom
  of every `step` on `zoom` in the raw filter) is applied to a
  density-gated overlay filter
- **THEN** it returns the all-raw zoom the importance ladder alone
  returned before the clause was added

#### Scenario: Plates and twins stay ungated

- **WHEN** the filter is passed through `ungated_filter` and through the
  frontend's twin-mirror rule (drop every top-level clause that reads
  `zoom`)
- **THEN** both return the count and importance clauses only

#### Scenario: Zooming in never drops a place

- **WHEN** a place is admitted at a zoom by a density-gated filter
- **THEN** it is admitted at every higher zoom of the layer

#### Scenario: The subset profile is untouched

- **WHEN** the subset twin of an overlay is bound
- **THEN** its raw filter is the static count filter and no layer reads
  `isolation_m`

### Requirement: Sort key ranks isolated places first

The full-profile POI overlay template and the presence template SHALL
take the raw and icon layers' `symbol-sort-key` from a `sort_key` binding
whose default is today's key (`-(importance × 10 + 5 when named)`). The
density variant SHALL keep importance the first key and add, inside a
kind, an isolation term: `-(importance × 10 + 2 × (5 − rank) + 5 when
named)` with `rank` 1–5 from the coalesced `isolation_m` (1 at ≥ 2,000 m,
2 at ≥ 1,000 m, 3 at ≥ 500 m, 4 at ≥ 250 m, 5 below), never reading
`zoom` (a zoom-dependent weight would have to be a top-level `step`).
Cluster layers SHALL keep their fixed key; icon twins carry none. With
the default binding the bound documents SHALL equal the committed parity
fixtures.

#### Scenario: Within a kind the isolated place wins

- **WHEN** two restaurants of equal importance (48) and equal name state
  compete for one slot, one at 2,800 m and one at 265 m
- **THEN** the isolated one has the lower (placed first) sort key

#### Scenario: Across kinds importance still wins

- **WHEN** a hospital (75) and a restaurant (48) compete
- **THEN** the hospital is placed first, whatever their isolation

#### Scenario: The default keeps parity

- **WHEN** the templates are bound with the default `sort_key`
- **THEN** every POI overlay and presence document equals the parity
  fixture of the pre-change document

### Requirement: Seed gate ties filter, sort key, tile field and floor together

The seed, the template save and the layer save SHALL reject a bound
filter or `sort_key` that reads `isolation_m` while the row's tile URL
does not BOTH request the field through `tile_extra_fields` AND set
`isolation_floor` through `tile_extra_params` (otherwise the tile carries
no property: the gate would pass everything and the key would be inert,
silently); the message SHALL name the row and the missing piece.
`tile_extra_fields` SHALL be empty or a comma-prefixed list of tokens from
the allowlist (`isolation_m`), each once, none already carried by the
template's `fields`; `isolation_floor` SHALL be an integer 0–100, set
once; anything else SHALL be rejected naming the value. A presence row
SHALL bind the same `tile_extra_fields` and `tile_extra_params` as its
overlay, so the two tile URLs stay identical.

#### Scenario: A filter without the field is rejected

- **WHEN** a row binds a `raw_filter` containing the density clause, the
  field requested and no `isolation_floor`
- **THEN** the save and the seed fail naming the row and the missing floor

#### Scenario: A sort key without the floor is rejected

- **WHEN** a row binds the density `sort_key` and an empty
  `tile_extra_fields`
- **THEN** the save and the seed fail naming the row and the missing field

#### Scenario: An unknown extra field is rejected

- **WHEN** a row binds `tile_extra_fields` to `,importance` (already
  carried) or `,density_rank` (not in the allowlist)
- **THEN** the save and the seed fail naming the token

#### Scenario: An out-of-range floor is rejected

- **WHEN** a row binds `tile_extra_params` to `&isolation_floor=101` or
  `&isolation_floor=48&isolation_floor=50`
- **THEN** the save and the seed fail naming the value

#### Scenario: Presence and overlay stay on one tile URL

- **WHEN** a family's overlay and presence rows are bound with the field
  and the floor
- **THEN** both tile URLs carry `isolation_m` in `fields` and the same
  `isolation_floor`, and are otherwise identical

### Requirement: Versioning and staged rollout

The mechanism SHALL ship disabled: with every binding at its default no
served document changes. Enabling the gate SHALL be a data change —
bindings on the overlay rows, their subset twins (nothing) and the
presence rows — that the seed ownership rules of `map-style-templates`
treat like any binding value (an untouched row follows the seed; a
threshold edited in the admin survives re-seeds and is reported). The
geoplaces tile `?v=` SHALL rotate when the function starts computing the
field (the explicit `revision`); a floor change SHALL be a new tile-cache
namespace for that family only (the value is part of the URL), with no
data aggregate involved; a style's `?v=` SHALL rotate with its bindings and
its template's tokens through the existing version inputs, with no
`STYLE_COMPOSITION_REVISION` bump (the composer is unchanged). Rolling
back SHALL be possible by rebinding the previous filter, sort key, extra
field and tile parameters in the admin, without a deploy.

#### Scenario: Off by default

- **WHEN** the mechanism is deployed and seeded
- **THEN** every POI tile URL carries no extra field and no
  `isolation_floor`, every raw filter equals its pre-change binding and
  every sort key is today's

#### Scenario: A flip is row data

- **WHEN** the restaurant overlay row's `raw_filter`, `sort_key`,
  `tile_extra_fields` and `tile_extra_params` are bound to the density
  values in the admin
- **THEN** only that row's `style_version` and body change, the presence
  row still requests the same tiles as the overlay once it is bound the
  same way, and the values survive the next `map_seed` as a customization

#### Scenario: A floor change is a cache namespace

- **WHEN** a family's `isolation_floor` is changed from 48 to 50
- **THEN** only that family's opted-in tile URLs change, no other
  geoplaces tile URL rotates, and the newly requested tiles carry values
  measured among places of importance ≥ 50

#### Scenario: Rollback without a deploy

- **WHEN** the previous binding values are restored in the admin
- **THEN** the served documents equal the pre-flip ones and no tile URL
  requests the field any more
