# poi-density-rank Delta

## ADDED Requirements

### Requirement: Isolation of a POI

The system SHALL store an `isolation_m` value on every geoplace it has
computed it for: the distance in metres from the place to the 20th nearest
place of the same POI family among that family's DRAWABLE places — public
and active places whose `importance` is at least the family's kind floor —
capped at 3,000 m (a place with fewer than twenty drawable colleagues
within the cap carries the cap). The POI families are the ten overlay
families (restaurant, health_and_emergency, outdoor_services, groceries,
shopping, tourism, services, finance, utilities, automotive); the kind
floors, the neighbour count and the cap SHALL be defined in one module
(`geometries.config.density`) that the basemaps seed also reads to build
its presence importance clauses, so the set the value measures is exactly
the set the presence admits (an overlay row may admit a lower importance
through its own binding). The value SHALL be recomputed by a management command
(`geoplaces_isolation`, with a report of per-family quantiles) and as the
last step of the OSM import for the families it imported; a recompute SHALL
write `modified` only on rows whose value changed. A place without a value
SHALL be read as isolated (the cap) by every consumer — it SHALL never be
hidden by the density gate.

#### Scenario: A village place is isolated

- **WHEN** the ten drawable restaurants of a village have no twentieth
  drawable colleague within 3 km
- **THEN** each carries `isolation_m = 3000`

#### Scenario: A city place is crowded

- **WHEN** the twentieth drawable colleague of a restaurant lies 333 m
  away
- **THEN** the restaurant carries `isolation_m = 333`

#### Scenario: Invisible places do not crowd

- **WHEN** thirty information boards (importance below tourism's kind
  floor) surround a museum
- **THEN** the boards are not counted and the museum's value is its
  distance to the twentieth DRAWABLE tourism place

#### Scenario: A quiet recompute moves nothing

- **WHEN** `geoplaces_isolation` runs twice without any place change
- **THEN** the second run updates no row and no geoplace's `modified`
  changes

#### Scenario: A real change rotates the tile version

- **WHEN** a recompute changes a place's `isolation_m`
- **THEN** that row's `modified` moves and the geoplaces tile-source
  version (the `?v=` of every style that serves geoplaces tiles) changes
  within the memo window

#### Scenario: No value reads isolated

- **WHEN** a place has no `isolation_m` (saved outside the import) and
  the tile function is asked for the field
- **THEN** the feature carries the cap, and a density-gated layer admits
  the place from its floor

### Requirement: Opt-in tile projection

`get_geoplaces_for_tiles` SHALL emit `isolation_m` as a feature property
only when the request's `fields` names it (the `elevation` rule): then
every raw-path feature and every graduated individual of the clustered
path SHALL carry it (the stored value, the cap in place of NULL) and no
cluster feature SHALL; a tile that does not name the field SHALL be
byte-identical to a tile served before this capability existed. The tile
function SHALL read the stored value and SHALL NOT compute isolation;
`geoplaces_cluster_membership` and `geoplaces_cluster_grid_size` SHALL be
unchanged, so every cluster feature's `count` still equals the near
endpoint's count for its anchor. Requesting the field SHALL be its own
database tile-cache namespace. The change to the function body SHALL ship
with a bump of the geoplaces entry's explicit `revision` in
`VERSIONED_TILE_SOURCES` and a purge of the tile cache.

#### Scenario: Opt-in on the raw path

- **WHEN** a zoom above every family's transition zone is requested with
  `isolation_m` in `fields`
- **THEN** every raw feature carries its stored value and the same tile
  requested without the field carries none

#### Scenario: Opt-in on the transition twin

- **WHEN** a zoom inside a family's transition zone is requested with the
  field
- **THEN** the graduated individuals carry it and the cluster features of
  the same tile do not

#### Scenario: Cluster counts still sync

- **WHEN** a tile is requested with the field and a cluster feature's
  anchor is queried on `GET /v1/geoplaces/near` with the tile's zoom and
  knobs
- **THEN** the endpoint's `count` equals the feature's `count` — the
  membership helper is untouched

#### Scenario: The field is a cache namespace

- **WHEN** the same tile is requested twice, once with and once without
  the field
- **THEN** two cache rows exist and each response is the one requested

#### Scenario: The revision rotates every geoplaces tile URL

- **WHEN** the migration that adds the field is deployed
- **THEN** the geoplaces tile version changes once through the explicit
  `revision` bump, so no edge or browser keeps a tile from before the
  function change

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
to the cap; the layer requests the field through its tile URL (see the
seed gate); the clause appears on full-profile layers only and never on a
cluster layer. Selection plates, icon twins and their published manifest
filters SHALL be the filter without the clause (it is zoom-dependent as a
whole); a hover plate SHALL carry it, being its icon layer's filter. The
importance condition of a density-gated filter MAY be the family's kind
floor (a lower one on an overlay row).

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

### Requirement: Seed gate ties filter, sort key and tile field together

The seed, the template save and the layer save SHALL reject a bound
filter or `sort_key` that reads `isolation_m` while the row's tile URL
does not request the field through `tile_extra_fields` (the gate would
pass everything and the key would be inert, silently). `tile_extra_fields`
SHALL be empty or a comma-prefixed list of tokens from the allowlist
(`isolation_m`), each once, none already carried by the template's
`fields`; anything else SHALL be rejected naming the value. A presence
row SHALL bind the same `tile_extra_fields` as its overlay, so the two
tile URLs stay identical.

#### Scenario: A filter without the field is rejected

- **WHEN** a row binds a `raw_filter` containing the density clause and
  an empty `tile_extra_fields`
- **THEN** the save and the seed fail naming the row and the missing
  field

#### Scenario: An unknown extra field is rejected

- **WHEN** a row binds `tile_extra_fields` to `,importance` (already
  carried) or `,density_rank` (not in the allowlist)
- **THEN** the save and the seed fail naming the token

#### Scenario: Presence and overlay stay on one tile URL

- **WHEN** a family's overlay and presence rows are bound with the field
- **THEN** both tile URLs carry `isolation_m` in `fields` and are
  otherwise identical

### Requirement: Versioning and staged rollout

The mechanism SHALL ship disabled: with every binding at its default no
served document changes. Enabling the gate SHALL be a data change —
bindings on the overlay rows, their subset twins (nothing) and the
presence rows — that the seed ownership rules of `map-style-templates`
treat like any binding value (an untouched row follows the seed; a
threshold edited in the admin survives re-seeds and is reported). The
geoplaces tile `?v=` SHALL rotate when the function starts computing the
field (the explicit `revision`) and whenever a recompute changes values
(through `modified`); a style's `?v=` SHALL rotate with its bindings and
its template's tokens through the existing version inputs, with no
`STYLE_COMPOSITION_REVISION` bump (the composer is unchanged). Rolling
back SHALL be possible by rebinding the previous filter, sort key and
extra field in the admin, without a deploy.

#### Scenario: Off by default

- **WHEN** the mechanism is deployed and seeded
- **THEN** every POI tile URL carries no extra field, every raw filter
  equals its pre-change binding and every sort key is today's

#### Scenario: A flip is row data

- **WHEN** the restaurant overlay row's `raw_filter`, `sort_key` and
  `tile_extra_fields` are bound to the density values in the admin
- **THEN** only that row's `style_version` and body change, the presence
  row still requests the same tiles as the overlay once it is bound the
  same way, and the values survive the next `map_seed` as a customization

#### Scenario: Rollback without a deploy

- **WHEN** the previous binding values are restored in the admin
- **THEN** the served documents equal the pre-flip ones and no tile URL
  requests the field any more
