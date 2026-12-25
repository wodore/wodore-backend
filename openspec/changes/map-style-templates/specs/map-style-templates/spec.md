# map-style-templates Delta

## ADDED Requirements

### Requirement: Style template registry

The system SHALL maintain style templates (`MapStyleTemplate`) with a
`slug`, a rendering `profile` (`full` | `subset`) unique per
`(slug, profile)`, an admin-only name and description, the template
`document` (JSONB — a MapLibre style carrying binding tokens, parameter
tokens and environment tokens), an optional `bindings_schema` declaring the
binding keys the document uses, a rules `version` (the
`@maplibre/maplibre-gl-style-spec` release for `full`, the subset revision for
`subset`), optional `styl_ignored_rules`, and a `seed_digest` ownership
marker that carries a database default of "empty" (an image that does not
know the column can still insert rows on this schema). `MapLayer` SHALL
reference a template through a nullable
`style_template` foreign key (PROTECT) and carry per-row `style_bindings`
(JSONB). A family of layers that share one grammar SHALL be representable as
one template row per profile, each bound by many layer rows (templates
have no device-tier dimension: spec variants of a bound row bind the same
template row). Deleting a template that layer rows still reference SHALL be
rejected.

A schema-neutral command SHALL materialize every template-bound row into an
inline document (the template's rules `version` and styl ignore list, the
template reference and bindings cleared) without changing the schema. The
schema migration SHALL be reversible: its backward step SHALL perform the
same materialization before dropping the template columns and table, so that
the previous style-source constraint holds again.

#### Scenario: One template pair serves ten layers

- **WHEN** templates `poi-overlay/full` and `poi-overlay/subset` exist and
  the ten POI overlay groups are bound to them
- **THEN** exactly two template rows exist for the family, each full-profile
  layer row references the `full` row and each subset row the `subset` row

#### Scenario: Referenced template cannot be deleted

- **WHEN** a curator deletes a template that any layer row still references
- **THEN** the deletion is rejected; deleting an unreferenced template
  succeeds

#### Scenario: Materialize command is schema-neutral

- **WHEN** the materialize command runs on a seeded database
- **THEN** every previously template-bound row carries an inline `style`
  equal to its last bound document, a `version` and a styl ignore list, no
  row references a template, and the three-way style-source constraint holds
  for every row

#### Scenario: Backward migration materializes bound rows

- **WHEN** the schema migration is reversed on a seeded database
- **THEN** every previously template-bound row carries an inline `style`
  equal to its last bound document and a `version`, no row references a
  template, and the previous style-source constraint holds for every row

#### Scenario: Rows can be inserted without a digest

- **WHEN** a layer row is inserted without a `seed_digest` (the previous
  image's seed re-creating a row on the migrated schema)
- **THEN** the insert succeeds and the row reads as never seeded

### Requirement: Binding tokens and resolution

Templates SHALL use `{{layer.<key>}}` binding tokens (key grammar `[a-z0-9_]+`) as standalone JSON nodes
(replaced by the binding's JSON value — a scalar or a subtree), inline within
longer strings, and within object keys (scalars only in the last two cases).
Values SHALL come from the layer row's own columns for the reserved built-ins
`layer.slug`, `layer.min_zoom` and `layer.max_zoom`, and from the row's
`style_bindings` for every other key. A `null` binding SHALL remove the node
(the object property or the array element); a `null` in an inline or key
position SHALL be an error. Integral floats SHALL be normalized (whole-node
values become integers, inline values render without a trailing `.0`);
booleans render as `true`/`false`; two object keys that collide after
substitution SHALL be an error; a `json` binding's subtree is inserted as-is
and is not re-scanned for binding tokens. Binding SHALL run server-side — in
resolved and in tokenized mode — before comment stripping, environment
substitution, parameter resolution and URL absolutization. No `{{layer.…}}`
token SHALL appear in a served document. Any binder error while producing a bound document at serve time — a leftover binding token, a missing required key, a `null` in an inline or key position, a key collision (states the save and seed gates reject) — SHALL make the layer not servable: absent from the layers, layer-detail and catalog views, 404 on the style endpoint, and logged once naming the layer and the reason. A presence block that cannot be served — a bound one that fails to bind, or an inline one that cannot be served — SHALL be left out of the basemap composition with a warning, and the basemap SHALL still be served. Binding keys stored on a row that the stored template's schema does not declare SHALL be ignored at bind time (they are rejected at save and seed).

#### Scenario: Whole-node, inline and key substitution

- **WHEN** a template contains the source key `"wd-{{layer.slug}}"`, the
  value `"minzoom": "{{layer.min_zoom}}"` and the URL
  `…/sdf_sprite/{{layer.sprite_collection}}`, and is bound to a row with
  slug `restaurant`, `min_zoom` 5 and `sprite_collection` `restaurant`
- **THEN** the bound document has the source key `wd-restaurant`,
  `"minzoom": 5` (an integer, although the column is a float) and the URL
  `…/sdf_sprite/restaurant`

#### Scenario: Subtree binding

- **WHEN** a binding's value is a MapLibre expression (a list)
- **THEN** the whole-node token is replaced by that expression, in both
  serving modes

#### Scenario: Null removes the node

- **WHEN** a template property is the whole-node token
  `{{layer.icon_overlap}}` and the bound row provides no value and the
  schema default is `null`
- **THEN** the property is absent from the bound document and the parent
  object is otherwise unchanged

#### Scenario: Built-ins follow the row

- **WHEN** a bound layer's `min_zoom` column changes from 9 to 8
- **THEN** the bound document's `minzoom` values follow without any template
  or binding edit, the bound-document memo does not serve the previous
  document, and the layer's style-version token rotates

#### Scenario: Leftover token is not served

- **WHEN** a bound row's stored bindings lack a key its template references, or binding fails for any other reason
- **THEN** the layer is absent from the layers and catalog views, the layer-detail and style endpoints answer 404, and one warning names the layer and the reason

#### Scenario: A presence block that fails to bind is skipped

- **WHEN** a bound presence row's document cannot be produced (leftover token or any other binder error), or an inline presence row carries a binding token
- **THEN** the basemaps composing it are served without that block and a warning names the presence row and the reason

### Requirement: Binding schema

A template SHALL declare in `bindings_schema` every non-built-in binding key
its document uses: a `type` (`string` | `number` | `integer` | `boolean` | `json`)
and optionally `default`, `min`, `max` and `description`. "Optional" means "has a
default"; `default: null` is valid for any type. An `integer` binding SHALL take a
whole number (an integer, never a boolean); `min`/`max` apply to `number` and
`integer`. Saving a template that
references an undeclared key, declares a reserved built-in key, or declares an
unknown type SHALL be rejected. Saving or seeding a bound layer with an
undeclared key, a value of the wrong type or outside `min`/`max`, or without a
required key (no `default`, not bound) SHALL be rejected naming the key. An
absent optional key SHALL take its schema `default`. When a template is
saved, binding keys on its bound rows that the new document no longer
references SHALL be treated as stale and pruned with a warning rather than
rejected; every key the new document references SHALL still be provided by
every bound row, directly or by default.

#### Scenario: Undeclared token rejected

- **WHEN** a template whose document contains `{{layer.icon_root}}` is saved
  without `icon_root` in its `bindings_schema`
- **THEN** the save is rejected naming the undeclared key

#### Scenario: Built-in cannot be declared

- **WHEN** a `bindings_schema` declares `slug`, `min_zoom` or `max_zoom`
- **THEN** the save is rejected naming the reserved key

#### Scenario: Out-of-range binding rejected

- **WHEN** a layer binds `cluster_max_zoom: 19` to a template that declares
  the key as `number` with `min` 0 and `max` 18
- **THEN** the save (or the seed) is rejected naming the key and the range

#### Scenario: Fractional zoom binding rejected

- **WHEN** a layer binds `cluster_max_zoom: 12.5` (or `true`) to a template
  that declares the key as `integer`, or a template declares an `integer`
  key with a fractional default
- **THEN** the save (or the seed) is rejected naming the key

#### Scenario: Missing required binding rejected

- **WHEN** a layer is saved bound to a template whose key `category_tree`
  has no default and the row's `style_bindings` lack it
- **THEN** the save is rejected naming the missing key

#### Scenario: Default applied

- **WHEN** a template declares `raw_filter` with a default and the bound row
  does not set it
- **THEN** the bound document uses the default value

#### Scenario: Stale key is pruned, required rename is explicit

- **WHEN** a template stops referencing a key and is saved
- **THEN** the save succeeds, the bound rows lose that binding key with a
  warning, and the save still fails if the new document references a
  required key the rows do not provide

### Requirement: Template and bound-document validation

Validation SHALL run on the bound (effective) document wherever the stored
inline document is validated today — model save (`MapLayer.clean()`), the
seed gate, the `validate_map_styles` sweep, `dump_map_styles` and the admin
preview — with the same stack per profile (structural checks, unknown
parameter tokens against the row's links, the subset walker for `subset`
rows, styl). Saving a template SHALL validate the bound document of every
active layer that binds it, and a failure SHALL name the layer; when no layer
binds it, the template bound with the schema defaults SHALL be validated, and
skipped with a warning when a required key has no default. Every parameter
token a template references SHALL be linked by every layer bound to it. The
seed SHALL validate every template × binding document it is about to write
**before** writing any style document, and SHALL write every template and
layer row of a run in one transaction (a failure between the templates and
the rows leaves no rewritten template behind). The `validate_map_styles`
sweep SHALL also fail an inline row whose stored document carries a binding
token or references a parameter token the row does not link. The sprite/font asset watcher and the
external-asset verifier SHALL collect their probes from bound documents too.
`dump_map_styles` takes no database: it SHALL bind the seed's code-side
templates with the seed's bindings and write one document per seed-defined
bound row (`{slug}--{spec}--{profile}.json`) and the bound presence blocks,
with parameter tokens resolved to the seed defaults.

#### Scenario: Template edit that breaks one layer is rejected

- **WHEN** a template is saved with a change that makes the bound document of
  one bound layer fail the subset walker or styl
- **THEN** the save is rejected naming that layer and the violation

#### Scenario: Template with no bound layer validates against defaults

- **WHEN** a new template with no bound layer is saved and every required key
  has a schema default
- **THEN** the document bound with the defaults is validated with the
  template profile's stack

#### Scenario: Dump writes bound documents without a database

- **WHEN** `dump_map_styles` runs on a checkout with no database
- **THEN** the output contains a resolved document for every seed-defined
  bound row (`restaurant--medium--full.json`,
  `restaurant--medium--subset.json`, …) and the composed basemap documents
  carry the bound presence blocks; both CI validators pass over them

#### Scenario: Seed fails before any style write

- **WHEN** `map_seed` finds a template × binding document that fails
  validation
- **THEN** it exits non-zero naming the template and the row, and no style
  document (template document, inline style or binding) has been written

#### Scenario: Watcher probes bound sprite packs

- **WHEN** the Martin asset watcher collects its probes
- **THEN** the sprite URLs of layers that only exist as bound templates (e.g.
  `/sdf_sprite/restaurant`) are probed, so a regenerated pack rotates the
  `sprites` version

#### Scenario: Sweep fails on a drifted bound document

- **WHEN** the `validate_map_styles` sweep runs and a bound document is
  outside its profile's rules or still contains a binding token, or an inline
  row's stored style carries a binding token or a parameter token the row
  does not link
- **THEN** the sweep fails nonzero naming the layer

### Requirement: Shared POI overlay templates

The seed SHALL provide the template pair `poi-overlay` (`full`, `subset`) for
the geoplaces POI overlays: one geoplaces vector source per group
(`wd-<group>` — `.mlt` tiles with `category_tree`, the `fields` list,
`max_label_zoom`, `cluster_max_zoom` and `cache_ttl_days=1`, followed by the
optional `tile_extra_params` binding (default empty), `encoding: mlt`,
`minzoom` equal to the layer floor, `maxzoom` 14, `promoteId: slug` on the
full profile only); one sprite entry per group (`wd-sdf-<group>` →
`/sdf_sprite/<collection>` on full, `wd-<group>` → `/sprite/<collection>` on
subset); the layers `wd-<group>-clusters`, `wd-<group>-selected`,
`wd-<group>-selected-icon`, `wd-<group>` on the full profile and
`wd-<group>-clusters`, `wd-<group>` on the subset profile, keeping today's
contracts (count-scaled cluster icons on full, hover in paint properties
only, the selection plate, importance-negated sort keys, the label step at
`max_label_zoom`). The ten POI overlays (restaurant, health_and_emergency,
outdoor_services, groceries, shopping, tourism, services, finance, utilities,
automotive) SHALL bind it. The per-group values — `category_tree`,
`sprite_collection`, `icon_root`, `cluster_max_zoom`, `max_label_zoom`, and
the floor as the row's `min_zoom` — SHALL be seed data. Group-specific catalog
data (name, description, legend, category links, filter config) SHALL stay on
the layer rows.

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

### Requirement: Shared POI presence template

The seed SHALL provide the `poi-presence` template (`full` profile only) —
the passive basemap presence grammar of `accommodations-presence`: a
selection plate, mono SDF icons in the category colour (icons always draw and
never claim space) and a name layer, composed below the basemaps' keeper-label
band, with one geoplaces source per family whose tile URL equals the
overlay's (`category_tree`, `fields`, `max_label_zoom`, `cluster_max_zoom`,
`cache_ttl_days=1` and `tile_extra_params`, from the same bindings) so that
toggling the overlay reuses the tiles the presence already fetched. A POI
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
  (`category_tree`, `fields`, `max_label_zoom`, `cluster_max_zoom`,
  `cache_ttl_days=1`, plus any `tile_extra_params`) and the presence sprite
  entry has the same id and URL as the overlay's

#### Scenario: Subset basemaps stay uncomposed

- **WHEN** a `subset` basemap row is served
- **THEN** its document carries no presence layers, whatever its
  `presence_layers` links

#### Scenario: Presence template edit rotates the composed basemaps

- **WHEN** the `poi-presence` template is edited
- **THEN** every basemap that composes a bound presence row gets a new
  `style_version` and a re-rendered body
### Requirement: User-facing and admin-only knobs on shared templates

Binding values SHALL be admin-only: they SHALL NOT be serialized by the
layers and layer-detail endpoints. Parameters referenced by a template SHALL
remain the user-facing knobs through the existing registry and link model:
one `MapParameter` row MAY be linked by every layer bound to the template,
each link keeping its authored default and its per-layer user override (the
frontend stores overrides per overlay; a cross-overlay control is not part of
this change). The seed SHALL link `poi.icon_scale` (kind `number`, default 1,
min 0.5, max 2, step 0.1) to the ten full POI overlay rows and to no subset
row, with the multiplier on every stop of the three icon ladders —
`["*", v, "{{poi.icon_scale}}"]` on the raw layer's scalar stops,
`["*", v, "{{poi.icon_scale}}", COUNT_SCALE]` on the count-scaled `-clusters`
and `-selected-icon` stops; subset documents SHALL keep a
baked icon-size ladder (the subset whitelist has no multiplication and admits
a single zoom ladder per property). Visibility zooms SHALL NOT become
user-facing in this change.

#### Scenario: Bindings are not in the API

- **WHEN** the layers collection and a layer detail are requested
- **THEN** no entry carries `style_bindings` or any binding value under any
  key

#### Scenario: One shared parameter on ten layers

- **WHEN** the layers collection is requested
- **THEN** each of the ten full POI overlay entries lists exactly
  `poi.icon_scale` in `parameters` with default 1 and constraints 0.5–2 step
  0.1

#### Scenario: Subset twin carries no inert knob

- **WHEN** the subset row of a POI group is served
- **THEN** its `parameters` are empty and its icon-size ladders are literal
  zoom interpolations

#### Scenario: Tokenized document carries the shared knob

- **WHEN** a full POI overlay's style is fetched with `mode=tokenized`
- **THEN** the icon-size ladders of `-clusters`, `-selected-icon` and the
  raw layer contain `{{poi.icon_scale}}` as the multiplier of every stop,
  and the resolved mode substitutes 1

### Requirement: Optional importance gate

The `poi-overlay` templates SHALL expose two admin-only, data-only hooks,
both disabled in the seed so that the seeded documents equal today's:
`tile_extra_params` (type `string`, default empty — appended to the tile URL;
it may set the tile function's existing `importance_threshold` next to
`cluster_max_zoom`, which graduate high-importance places raw in the
transition zone while the rest stay clustered) and — full profile only —
`raw_filter` (type `json`, default today's count filter
`["==", ["get", "count"], 1]`), to which an admin MAY bind a zoom × importance
gate such as `["all", ["==", ["get", "count"], 1], [">=", ["get", "importance"],
["step", ["zoom"], 65, 11, 50, 13, 30, 14, 0]]]`. Only tile-URL parameters the
frontend forwards on cluster clicks may be set through `tile_extra_params`
(a test pins that the cluster parameters of every seeded tile URL are a subset
of the frontend's forwarded set — today `importance_threshold`,
`cluster_max_zoom`, `cluster_radius_m`, `cluster_ref_zoom`); other parameters
wait for a frontend change. Every value in `tile_extra_params` SHALL be an
integer except `cluster_radius_m` (a float) — the tile function casts the
others `::int` and fails every tile on a value it cannot cast — and no
parameter SHALL be set twice. The subset template SHALL keep a static count
filter. The schemas' descriptions SHALL state that the tile-parameter hook
needs no frontend change; that the filter hook is replaced client-side by the
frontend's type filter on the layers listed in the filter config until a
frontend change composes authored filters; that a filter's zoom is the
floored view zoom (MapLibre reparses overzoomed vector tiles), so stops above
the source's `maxzoom` are possible and the documented example flattens at z14
by choice; and that thresholds must be chosen per group against the real
importance distribution. The documented filter example SHALL be kept valid: a
parameter-resolved bound document using it is committed as a fixture that both
CI validators check. A new server-side `min_importance` tile parameter is out
of scope of this change.

#### Scenario: Off by default

- **WHEN** the seed has run
- **THEN** every POI overlay's tile URL carries no extra parameter, every
  raw layer filter equals `["==", ["get", "count"], 1]`, and no document
  contains an importance condition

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

#### Scenario: The documented filter example flattens by z14

- **WHEN** the documented example expression is inspected
- **THEN** its last `step` output is 0 from zoom 14 on, so nothing is hidden
  once every place is raw
### Requirement: Seed ownership by content fingerprint

`map_seed` SHALL record a `seed_digest` — the SHA-256 over the canonical JSON
of what it wrote — on every template row it defines (over its `document` and
`bindings_schema`, so a schema-only edit counts as a customization; a
customized template is left untouched as a whole row: document, schema,
`version`, ignore list) and on every layer row it defines (over the row's
seeded style content: inline `style`, `style_bindings` and the template the
row binds). Fingerprints and the seed's comparisons SHALL run over the
canonical JSON with integral floats read as integers, so a stored document
that differs from the seed's in number form only (an admin editor re-save)
is the seed's document — neither rewritten nor reported customized. On a
re-run the
seed SHALL overwrite such content only while the stored content still hashes
to the recorded digest (untouched since the previous seed run); content that
hashes differently SHALL be left untouched and reported as customized. The
template identity being part of the fingerprint, an untouched row SHALL
follow a seed-side change of the template it binds (it is re-bound), and a
row a curator re-bound to another template SHALL be customized. The
seed SHALL never change a row's style-source kind on its own: a stored inline
row whose seed definition is bound (a detached row) is left untouched —
`style`, `version` and `styl_ignored_rules` — and reported as detached; a
stored bound row whose seed definition is inline (rollback, redeploy) is
claimed like a first run. A row with no recorded digest SHALL be written and
claimed as every deploy does today (for the ten POI overlays the run also
reports rows whose stored document differs from the committed reference
fixture). The flag `--force-styles` SHALL write regardless, re-attach detached
rows and record the new digests. A `MapLayer` or `MapStyleTemplate` row SHALL
NOT be saved when none of the seed's fields for it differ from the stored
values; recording a digest on an otherwise unchanged row SHALL NOT move its
`modified` timestamp (so no style token rotates). For a customized template
the seed SHALL write only the binding keys the stored template's schema
declares, report any key the stored template needs that the seed no longer
provides, and never remove a parameter link that the stored template's
document references; a parameter SHALL be linked to a row only if the row's
stored document — inline, or the stored template of a bound row — references
its token. All other seeded fields (name, description, `config`, legends,
category links) SHALL keep being rewritten on every run. The admin SHALL show
the derived state — seeded (equal to the last seed) or customized — on
template rows and on layer rows; *detached* is a report of the seed run (an
inline row whose seed definition binds a template), not a row state.

#### Scenario: Untouched content follows the seed

- **WHEN** the seed definition of a template (or of a row's bindings) changes in code and `map_seed` runs on a database where the stored content equals the recorded digest
- **THEN** the content is rewritten and the new digest recorded

#### Scenario: Number form is not an edit

- **WHEN** a seeded inline document or template was re-saved through the
  admin editor, which writes integral floats as integers, and `map_seed` runs
- **THEN** the content is not rewritten, the row still reads as seeded and the
  run reports nothing customized

#### Scenario: A seed-side template change reaches an untouched row

- **WHEN** the seed definition of an untouched bound row moves to another
  template the seed defines and `map_seed` runs
- **THEN** the row is re-bound to that template with the seed's bindings and
  reads as seeded

#### Scenario: A curator's re-binding survives a re-seed

- **WHEN** a curator re-binds a seeded row to another template and `map_seed`
  runs
- **THEN** the row keeps its template and bindings and is reported as
  customized (reclaimed only by `--force-styles`)

#### Scenario: Hand edit survives a re-seed

- **WHEN** a curator edits a template's document, a seeded row's inline `style` or a seeded row's `style_bindings` in the admin and `map_seed` runs with a changed seed definition
- **THEN** the stored content is unchanged, the run reports the row as customized, and the served documents reflect the edit

#### Scenario: Detached row survives a re-seed

- **WHEN** a curator detaches a bound row and `map_seed` runs
- **THEN** the row keeps its inline document, `version` and styl ignore list, and is reported as detached

#### Scenario: Materialize keeps untouched rows seed-owned

- **WHEN** the schema-neutral materialize command runs and `map_seed` (this
  image, its definitions bound) runs afterwards
- **THEN** every row whose content still matched its fingerprint when it was
  materialized is bound again (0 detached); a row customized before the
  materialize keeps its stale fingerprint and is reported as detached

#### Scenario: Force re-attaches and reclaims

- **WHEN** `map_seed --force-styles` runs
- **THEN** customized content is overwritten with the seed definitions, detached rows are bound again, and the digests are recorded

#### Scenario: First run claims as today and reports reference differences

- **WHEN** `map_seed` runs on a database migrated from before this change (no digests recorded)
- **THEN** it writes the current seed content and records the digests, and it reports how many POI overlay rows differed from the reference fixture before being written

#### Scenario: Seed-time dynamic content still flows

- **WHEN** category colours change in the database and `map_seed` runs on an untouched transport document
- **THEN** the document is rewritten with the new colours

#### Scenario: No-op run writes nothing

- **WHEN** `map_seed` runs twice without any change in code or data
- **THEN** the second run saves no `MapLayer` or `MapStyleTemplate` row, no `modified` timestamp of such a row moves, and every served `style_version` token is unchanged

#### Scenario: Customized template keeps its bound rows consistent

- **WHEN** a template is customized and the seed's binding key set changed
- **THEN** the seed writes only the keys the stored template's schema declares, keeps every parameter link the stored document references, and fails before any style write if the stored template needs a key the seed no longer provides

#### Scenario: A token-less row gets no inert knob

- **WHEN** the seed links parameters for a row whose stored document does not reference a parameter token the seed definition uses
- **THEN** that parameter is not linked to the row

#### Scenario: Non-style fields stay seed-owned

- **WHEN** a curator edits a seeded row's `config` (or name, legend, category links) and `map_seed` runs
- **THEN** the value is reset to the seed definition
### Requirement: Admin editing, detach and preview

The admin SHALL keep today's live-editing model — the browser posts the
unsaved content, the server lints, resolves and composes it, the browser
renders the map — for templates and bound rows. The template change page
SHALL offer a document editor, a `bindings_schema` editor, a picker of the
bound layers to preview as, a variables panel (one row per schema key: type,
default and the preview subject's value, editable for the preview), a
basemap picker, a read-only list of the bound layers with links, the derived
seed state, and the map. Each change SHALL be previewed as the template
bound with the subject's bindings — panel overrides winning — linted as that
bound document, resolved and composed; a token the subject does not provide
SHALL be a lint error naming the token; a template with no bound layer SHALL
preview against the schema defaults. On a template-bound layer row the admin
SHALL offer a bindings editor, the bound document read-only, the serving URL,
the same live preview of the bound document, and a **Detach from template**
action that copies the currently bound document into the row's inline
`style`, clears `style_template` and `style_bindings`, and records the
template's `version` and `styl_ignored_rules`. The inline `style` editor
SHALL NOT be offered on bound rows. The rendered document SHALL NOT be
edited inside the template editor (there is no reverse mapping); a
per-group change is a binding change, a structural one-off a detach. The
template preview SHALL require the change permission on style templates (the
layer preview keeps the change permission on map layers — both resolve
environment secrets); lint findings of a bound document SHALL be reported by
path; deleting a referenced template SHALL be refused with a readable error.

#### Scenario: Template editor previews through a chosen layer

- **WHEN** a curator edits `poi-overlay/full` in the template editor with
  the `restaurant` row selected as the preview subject
- **THEN** the preview shows the document bound with restaurant's bindings,
  the lint findings are those of that bound document, and a token restaurant
  does not provide is reported as an error naming the token

#### Scenario: Variables panel tries values live

- **WHEN** the curator changes a variable's value in the template editor's
  variables panel
- **THEN** the preview re-renders with the overridden value and nothing is
  saved until the curator saves the layer's bindings

#### Scenario: Template preview needs the template permission

- **WHEN** a staff user without the change permission on style templates posts
  a template preview
- **THEN** the endpoint answers 403 and resolves no secret; with the
  permission it binds, lints and returns the bound document with findings
  reported by path

#### Scenario: Deleting a referenced template is refused readably

- **WHEN** a curator deletes a template that a layer row still references
- **THEN** the admin shows an error naming the bound layers instead of a
  server error

#### Scenario: Bound layer editor edits the variables

- **WHEN** a curator edits a binding on a bound layer row
- **THEN** the live preview shows the bound document with the new value and
  the inline style editor is not offered

#### Scenario: Edit once, every bound layer follows

- **WHEN** a curator changes the halo ladder in `poi-overlay/full`
- **THEN** all ten full POI documents served afterwards carry the change,
  each with its own bindings, and no other template's documents change

#### Scenario: Detach keeps rendering

- **WHEN** a curator detaches `utilities` from `poi-overlay`
- **THEN** the row has an inline `style` equal to the previously bound
  document, no template, a `version` and styl ignore list equal to the
  template's, and the served document is unchanged

### Requirement: Parity on conversion

A committed fixture SHALL capture the twenty current POI overlay documents
(full and subset, all ten groups), generated from the seed library before the
conversion, with a `MANIFEST.sha256` beside them, and a test SHALL bind the
seeded `poi-overlay` templates with each group's seeded bindings and compare
canonical JSON text: subset documents equal their fixture exactly; full
documents equal their fixture except that every scalar stop `v` of the raw
layer's `icon-size` appears as `["*", v, 1]` and every count-scaled stop
`["*", v, COUNT_SCALE]` of `-clusters` and `-selected-icon` appears as
`["*", v, 1, COUNT_SCALE]` (the icon-size multiplier resolved with its
default), nothing else differing. The existing overlay contract tests SHALL
keep asserting the same contracts against bound documents, with only
mechanical changes (the count scale moves to index 3 of a stop value; the
seed-entry identity assertions become template and binding assertions).

#### Scenario: Bound equals stored

- **WHEN** the parity test runs for all ten groups and both profiles
- **THEN** every subset document equals its fixture and every full document
  equals its fixture modulo the icon-size multiplier — the conversion
  changes nothing else that renders

#### Scenario: Contracts still hold

- **WHEN** the amenity overlay contract tests run over bound documents
- **THEN** the band matrix, the tile-URL contract, the sprite fallback, the
  count-scaled cluster icons, the marker interaction contract and the subset
  walker results are the same as before the conversion
