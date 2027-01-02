# map-style-templates Delta

Supersets of the `map-style-templates` change's blocks (un-archived):
archive after it, so these texts replace theirs. One correction is folded
in: the importance-hook sentences and the "Off by default" scenario there
describe the state before PR #632 seeded the importance hooks; they are
stated here as the code has them, with this change's density hooks added.

## MODIFIED Requirements

### Requirement: Shared POI overlay templates

The seed SHALL provide the template pair `poi-overlay` (`full`, `subset`) for
the geoplaces POI overlays: one geoplaces vector source per group
(`wd-<group>` — `.mlt` tiles with `category_tree`, the `fields` list ending
in the optional `tile_extra_fields` binding (default empty — a
comma-prefixed list from an allowlist, today `isolation_m`, the opt-in tile
property of `poi-density-rank`), `max_label_zoom`, `cluster_max_zoom` and
`cache_ttl_days=1`, followed by the optional `tile_extra_params` binding
(default empty), `encoding: mlt`, `minzoom` equal to the layer floor,
`maxzoom` 14, `promoteId: slug` on the full profile only); one sprite entry
per group (`wd-sdf-<group>` → `/sdf_sprite/<collection>` on full,
`wd-<group>` → `/sprite/<collection>` on subset); the layers
`wd-<group>-clusters`, `wd-<group>-selected`, `wd-<group>-selected-icon`,
`wd-<group>` on the full profile and `wd-<group>-clusters`, `wd-<group>` on
the subset profile, keeping today's contracts (count-scaled cluster icons on
full, hover in paint properties only, the selection plate, importance-negated
sort keys — the raw layer's through the `sort_key` binding, default today's
key, the cluster layers' fixed — the label step at `max_label_zoom`). The ten
POI overlays (restaurant, health_and_emergency, outdoor_services, groceries,
shopping, tourism, services, finance, utilities, automotive) SHALL bind it.
The per-group values — `category_tree`, `sprite_collection`, `icon_root`,
`cluster_max_zoom`, `max_label_zoom`, and the floor as the row's `min_zoom` —
SHALL be seed data; `tile_extra_fields` and `sort_key` SHALL be seed data
too (empty and today's key until the density gate is enabled). Group-specific
catalog data (name, description, legend, category links, filter config) SHALL
stay on the layer rows.

#### Scenario: Ten groups, two templates

- **WHEN** the seed has run
- **THEN** the ten POI overlay rows carry no inline `style`, each references
  `poi-overlay` with its own profile, and exactly two `poi-overlay` template
  rows exist

#### Scenario: Bindings are data

- **WHEN** a curator changes the `cluster_max_zoom` binding of `tourism` from
  9 to 8 in the admin
- **THEN** the served tourism document's tile URL carries
  `cluster_max_zoom=8`, the other nine groups' documents are unchanged, and
  the value is still 8 after the next `map_seed` run

#### Scenario: Layer ids unchanged

- **WHEN** a bound POI group's full document is served
- **THEN** its layer ids are `wd-<group>-hover`, `wd-<group>-clusters`,
  `wd-<group>-selected`, `wd-<group>-selected-icon` and `wd-<group>`, and
  `metadata.wd:slot_layers` lists exactly those — the ids the filter
  config's `mapLayers` and the frontend rely on

#### Scenario: Extra tile fields are opt-in and validated

- **WHEN** a curator binds `tile_extra_fields` to `,isolation_m`
- **THEN** the served tile URL's `fields` list ends with `isolation_m`, and
  a value naming a token outside the allowlist, a token the template already
  carries or a second occurrence is rejected at save and at seed

#### Scenario: The sort key is a binding

- **WHEN** a curator binds `sort_key` to the density variant of
  `poi-density-rank`
- **THEN** the served raw layer carries exactly that expression, the
  cluster layer keeps its fixed key, and the default binding yields the
  pre-change key

### Requirement: Shared POI presence template

The seed SHALL provide the `poi-presence` template (`full` profile only) —
the passive basemap presence grammar of `accommodations-presence`: a
selection plate, mono SDF icons in the category colour (icons always draw and
never claim space) and a name layer, composed below the basemaps' keeper-label
band, with one geoplaces source per family whose tile URL equals the
overlay's (`category_tree`, `fields` including the `tile_extra_fields`
suffix, `max_label_zoom`, `cluster_max_zoom`, `cache_ttl_days=1` and
`tile_extra_params`, from the same bindings) so that toggling the overlay
reuses the tiles the presence already fetched; the icon layers'
`symbol-sort-key` is the `sort_key` binding (default today's key). A POI
family SHALL get a presence through one `role=presence` row
(`<family>-presence`) bound to that template with the bindings `family`,
`sprite_collection` and `label_min_zoom`: source `wd-basemap-<family>`, layer
ids `wd-basemap-<family>-*` (the always-replace namespace the frontend derives
from the overlay's slug), icon floor from the row's `min_zoom`, and a sprite
entry that reuses the overlay's sprite id `wd-sdf-<family>`. Composition into a
basemap SHALL remain the explicit `presence_layers` opt-in and SHALL NOT apply
to `subset` basemap rows. Which families get a presence row and which basemaps
compose them SHALL be seed data (an owner decision). Adding a family SHALL be a
coordinated release with the frontend, which keeps two hard-coded lists per
family: the families whose overlays toggle against a solid presence
(`PRESENCE_FAMILIES`) and the clickable presence layers of the amenity
selection entry (`<prefix>icons`, `<prefix>labels`, click floor − 1); the
family is added to both before or with the backend rows.

#### Scenario: Presence rows bind the shared template

- **WHEN** the seed has run with the families `restaurant` and
  `health_and_emergency` enabled
- **THEN** the rows `restaurant-presence` and `health_and_emergency-presence`
  exist with role `presence`, reference `poi-presence`, and their documents
  carry the source `wd-basemap-restaurant` /
  `wd-basemap-health_and_emergency`, the layer ids
  `wd-basemap-restaurant-*` / `wd-basemap-health_and_emergency-*` and the
  sprite entries `wd-sdf-restaurant` / `wd-sdf-health_and_emergency`

#### Scenario: Namespace is per family

- **WHEN** presence rows for two families are bound
- **THEN** every layer id of one family's block starts with
  `wd-basemap-<that family>-` and no layer id of the other family's block
  does, so the frontend's slug-derived per-family hiding hides exactly one
  family

#### Scenario: Presence tile URL equals the overlay's

- **WHEN** a family's presence document and its overlay document are compared
- **THEN** the presence source's tile URL query equals the overlay's
  (`category_tree`, `fields` including any `tile_extra_fields` suffix,
  `max_label_zoom`, `cluster_max_zoom`, `cache_ttl_days=1`, plus any
  `tile_extra_params`) and the presence sprite entry has the same id and URL
  as the overlay's

#### Scenario: Subset basemaps stay uncomposed

- **WHEN** a `subset` basemap row is served
- **THEN** its document carries no presence layers, whatever its
  `presence_layers` links

#### Scenario: Presence template edit rotates the composed basemaps

- **WHEN** the `poi-presence` template is edited
- **THEN** every basemap that composes a bound presence row gets a new
  `style_version` and a re-rendered body

### Requirement: Optional importance gate

The `poi-overlay` templates SHALL expose admin-only, data-only hooks.
`tile_extra_params` (type `string`, default empty — appended to the tile
URL; it may set the tile function's existing `importance_threshold` next to
`cluster_max_zoom`, which graduate high-importance places raw in the
transition zone while the rest stay clustered; seeded since 2026-12-24 with
the family's graduation line) and — full profile only — `raw_filter` (type
`json`, default the count filter `["==", ["get", "count"], 1]`), to which an admin MAY bind a zoom × importance
gate such as `["all", ["==", ["get", "count"], 1], [">=", ["get", "importance"],
["step", ["zoom"], 65, 11, 50, 13, 30, 14, 0]]]` (seeded since 2026-12-24 with
the family's bands) or — with the tile field requested through
`tile_extra_fields` and the family's floor set through `tile_extra_params` —
the density clause of `poi-density-rank` beside the importance condition; the
density hooks (`tile_extra_fields`, `isolation_floor`, `sort_key`, the clause
itself) SHALL be disabled in the seed until that change's flip. Only
tile-URL parameters the
frontend forwards on cluster clicks may be set through `tile_extra_params`
(a test pins that the cluster parameters of every seeded tile URL are a subset
of the frontend's forwarded set — today `importance_threshold`,
`cluster_max_zoom`, `cluster_radius_m`, `cluster_ref_zoom`) — with ONE
exception: the non-cluster `isolation_floor` of `poi-density-rank`, an
integer 0–100 set at most once, which shapes no cluster (the membership
helper never reads it, the frontend fetches tile URLs as they are served,
and the near endpoint needs none of it); every other parameter
waits for a frontend change. Every value in `tile_extra_params` SHALL be an
integer except `cluster_radius_m` (a float) — the tile function casts the
others `::int` and fails every tile on a value it cannot cast — and no
parameter SHALL be set twice. The subset template SHALL keep a static count
filter. The schemas' descriptions SHALL state that the tile-parameter hook
needs no frontend change; that the filter hook is replaced client-side by the
frontend's type filter on the layers listed in the filter config until a
frontend change composes authored filters (the density clause is dropped the
same way); that a filter's zoom is the floored view zoom (MapLibre reparses
overzoomed vector tiles), so stops above the source's `maxzoom` are possible
and the documented example flattens at z14 by choice; that thresholds must be
chosen per group against the real importance distribution; and that every
zoom-dependent clause of an overlay's raw filter SHALL end at the family's
all-raw zoom. The documented filter example SHALL be kept valid: a
parameter-resolved bound document using it is committed as a fixture that both
CI validators check — and so is a density-gated sample (the restaurant overlay
bound with the density clause and `isolation_m` in `fields`). A new
server-side `min_importance` tile parameter is out of scope of this change.

#### Scenario: Off by default

- **WHEN** the seed has run with the density hooks at their defaults
- **THEN** every POI overlay's tile URL carries no extra field and no
  `isolation_floor`, every raw layer filter carries no density clause and
  every sort key is the pre-change key

#### Scenario: The floor is the one non-cluster parameter

- **WHEN** a curator binds `tile_extra_params` to `&importance_threshold=60&isolation_floor=48`
- **THEN** the served tile URL carries both, the cluster parameters of the
  URL are still a subset of the frontend's forwarded set, and a value with
  `isolation_floor` outside 0–100, set twice, or any other non-cluster name
  is rejected at save and at seed

#### Scenario: Tile-parameter hook

- **WHEN** the `health_and_emergency` rows bind `tile_extra_params` to
  `&importance_threshold=65` and their `cluster_max_zoom` binding is set to 9
- **THEN** both served documents' tile URLs carry exactly those parameters
  and nothing else changed

#### Scenario: Hook parameters stay within the forwarded set

- **WHEN** the seed defines a POI binding whose `tile_extra_params` names a
  cluster parameter the frontend does not forward (e.g.
  `cluster_low_zoom_offset`)
- **THEN** the seed fails naming the parameter, and every seeded tile URL's
  cluster parameters are a subset of the forwarded set

#### Scenario: Filter hook keeps the validators green

- **WHEN** CI validates the committed gated sample (the documented example
  bound for `health_and_emergency`, full profile, parameter tokens resolved)
- **THEN** styl and the pinned maplibre validator both accept it

#### Scenario: Density-gated sample keeps the validators green

- **WHEN** CI validates the committed density-gated sample
- **THEN** styl and the pinned maplibre validator both accept it, its
  density clause's last stop equals its importance ladder's, and the
  ungated form of its filter carries no density clause

#### Scenario: The documented filter example flattens by z14

- **WHEN** the documented example expression is inspected
- **THEN** its last `step` output is 0 from zoom 14 on, so nothing is hidden
  once every place is raw
