# Proposal: map-style-templates

## Why

The ten POI overlays (restaurant, health_and_emergency, outdoor_services,
groceries, shopping, tourism, services, finance, utilities, automotive) are
ONE visual grammar, but the catalog stores it twenty times: one inline
`MapLayer.style` document per group per profile (`full` + `subset`), all
produced by a single builder (`seed_lib.amenity_overlay_style` /
`amenity_overlay_style_subset`) and rewritten by `map_seed` through
`update_or_create(…, defaults={"style": …})`. A re-seed therefore overwrites
every stored copy — a hand edit in the admin is lost on the next deploy — and
a visual change means editing twenty documents by hand, or a code change plus
a deploy. The owner asked for the opposite: FK one shared style from many
layers ("2 styles only — normal and subset — for all POIs", custom layers for
specials), group-specific values kept apart from the grammar, a few
user-facing knobs, and a seed that stops overwriting curated styles — and the
same sharing for the passive basemap presence that shows POIs while their
overlay is off.

## What Changes

- **Style templates become first-class rows.** New `MapStyleTemplate`
  (unique `(slug, profile)`, template `document`, declared
  `bindings_schema`, rules `version`, `styl_ignored_rules`, `seed_digest`).
  `MapLayer` gains a nullable `style_template` FK (PROTECT) and a
  `style_bindings` JSONB; a layer's style source becomes **exactly one of**
  inline `style`, external `style_url`, or template + bindings.
- **Binding tokens, resolved server-side.** Templates use `{{layer.<key>}}`
  tokens as values, inside longer strings and in object keys (source ids,
  layer ids, sprite ids, tile-URL parameters). They are substituted at serve
  time from the row's own columns (`slug`, `min_zoom`, `max_zoom`) and its
  `style_bindings`; a `null` binding removes the node (optional properties).
  Every client keeps receiving a complete document per layer at the same
  URLs under the same `?v=` contract — no binding token ever leaves the
  server. **Not a breaking change.**
- **The POI overlays bind to one template pair** (`poi-overlay` ×
  {full, subset}); the ten groups differ only in bindings
  (`category_tree`, `sprite_collection`, `icon_root`, `cluster_max_zoom`,
  `max_label_zoom`) and the row's `min_zoom`. The conversion is parity-pinned
  against a committed fixture of today's documents: equal on the subset
  profile, equal on the full profile except for the deliberately added
  icon-size multiplier.
- **Parameters vs. bindings.** Bindings are the admin-only per-layer knobs
  (never serialized to the API). Parameters remain the user-facing knobs and
  are shared across bound layers through the existing registry —
  `poi.icon_scale` (icon size) is linked to all ten full POI rows (the
  current frontend shows one control per overlay). No new "admin-only
  parameter" flag.
- **Importance gating: two data-only hooks, shipped off.** `tile_extra_params` (appends the tile function's existing `importance_threshold` next to `cluster_max_zoom` to the tile URL — parameters the frontend forwards on cluster clicks, so no frontend dependency) and
  `raw_filter` (a zoom → importance `step` filter on the full profile's
  raw-icon layer — enable only after the frontend composes authored
  filters). The seed binds neither, so the served documents stay identical
  to today's. The server-side `min_importance` tile parameter is explicitly
  deferred.
- **Shared presence template.** `poi-presence` (full profile) bound by one
  presence row per POI family with an explicit `family` binding, composed
  into the wodore vector basemaps through the existing `presence_layers`
  opt-in; the per-family `wd-basemap-<family>-*` namespace keeps today's
  frontend hiding working. Two coordinated frontend edits per family: the hard-coded `PRESENCE_FAMILIES` list (those overlays must not fade against their solid twin) and the selection claims that make the passive icons clickable.
- **Seed ownership by content fingerprint.** `map_seed` records what it
  wrote (`seed_digest` on templates and on layer rows — covering inline
  styles **and bindings**) and overwrites it on re-runs only while it is
  untouched since the last seed; customized content is reported and left
  alone, a detached row is never re-bound, unchanged rows are not written at
  all (no token rotation per deploy), and `--force-styles` reclaims. PR A's first run claims stored styles as every deploy does today and reports POI overlays that differ from a committed reference fixture, so a hand edit can be re-applied before the conversion.
- **Validation, CI and admin follow the effective document.** Save gates,
  seed gates (two-phase: validate everything before the first style write),
  the `validate_map_styles` sweep, `dump_map_styles` (code-based, no
  database) and the sprite/font watcher read the bound document. The admin
  edits a template once (live preview of a bound instance) and can detach a
  layer into an inline custom style that survives re-seeds.
- **Three deployable steps**: PR A mechanism (behaviour-neutral; ownership starts protecting edits with its first run), PR B conversion of the POI overlays, PR C presence. A schema-neutral materialize command plus a materializing
  reverse migration make each step revertible.
- **No API version bump.** `/v1/map/layers` and `/v1/map/styles/{slug}.json`
  keep their shape and URLs; only the ETag / `style_version` inputs grow
  (template row + bindings).

## Capabilities

### New Capabilities

- `map-style-templates`: the template registry, the binding token grammar
  and its resolution, binding schemas, template and bound-document
  validation, seed ownership by content fingerprint, admin editing and
  detach, the shared POI overlay and presence templates, user-facing vs.
  admin-only knobs, the optional importance-gating hooks.

### Modified Capabilities

- `map-layer-catalog`: *Layer registry* — the style source becomes exactly one of inline `style`, `style_url`, or template + bindings (bound rows carry no inline `version`; the row's profile must match the template's); the same block also catches up on the pre-existing `presence` role, which had no spec text;
  *Parameter registry* — the `layer.` token namespace is reserved and a
  parameter referenced from a template must be linked by every bound layer;
  *Seed and parity* — the seed no longer overwrites customized style content
  and never changes a row's style-source kind on its own.
- `map-style-api`: *Style endpoint — resolved mode* — template-bound layers
  are served as complete documents bound server-side in both modes;
  *Caching and API contract* — `style_version`, the style-body cache keys
  and the per-layer / catalog ETags fold the template row and the bindings.

## Impact

- `server/apps/basemaps/models.py` — new `MapStyleTemplate`;
  `MapLayer.style_template`, `style_bindings`, `seed_digest`;
  `style_xor_style_url` becomes a three-way constraint plus "version empty
  and bindings only when bound"; migration `basemaps/0019` (materializing
  backward step) and the schema-neutral command
  `map_templates_materialize`.
- `server/apps/basemaps/binding.py` (new: pure binder + token grammar),
  `resolution.py` (pipeline order), `validation.py` (token classes,
  binding-schema checks), `api.py` (effective documents in
  `get_map_style`, `style_version`, `_layer_version`, `catalog_version`,
  `basemap_composition`, cache keys; `BINDING_REVISION`),
  `tile_assets.py` (watcher and external-verifier probes), `admin.py`,
  `preview.py`.
- `server/apps/basemaps/seed_lib.py` — the two POI builders collapse into
  one template pair (`poi-overlay` full/subset) plus the presence template;
  `management/commands/map_seed.py` — templates seeded first, the ten
  overlay entries and the presence rows bind, fingerprint ownership
  (incl. bindings), no-op skip, two-phase writes, `--force-styles`;
  `dump_map_styles.py` and `validate_map_styles.py` read bound documents.
- Fixtures — the parity fixture of today's twenty POI documents (generated
  from `seed_lib`) and a gated sample document under `fixtures/styles/`
  for the CI validators.
- Tests — `tests/apps/basemaps/test_amenity_overlays.py` binds before
  asserting (same contracts); new `test_style_templates.py` (binder,
  validation, serving, caching, ownership, parity, migration both ways);
  `test_style_profiles.py` seed/sweep/dump cases extended.
- CI keeps its shape: the dump still emits every bound layer document
  (20 POI files) for styl and the pinned maplibre validator. The backend's
  validator pin (26.4.4) trails the frontend's (26.11.0) — a pre-existing
  drift to close separately; the probes behind this design pass on both.
- Frontend (`wodore-frontend-quasar`, read-only here): **no change for the
  overlay conversion** — one complete document per overlay, the same layer
  ids (`wd-<group>[-clusters|-selected|-selected-icon]`), the same sprite
  ids, the tokenized fetch path for the newly parameterized rows. Open PR
  wodore-frontend-quasar#421 is independent (it consumes
  `icon_url`/`icon_color`). **PR C needs two small frontend edits per presence family** — `PRESENCE_FAMILIES` in `utils/basemap-presence.ts` (no fade against the solid twin) and the clickable presence layers in `src/selection/map-layer-ids.ts` + the amenity selection entry — landed before or with the presence rows. Further frontend follow-ups identified, none required:
  composing authored filters when type filters are applied (today
  `setFilter` replaces them — a prerequisite for the filter-based gate), a
  parameter-aware `minzoom` clamp before visibility zooms can become
  user-facing, and a global-override level if one icon-size control for all
  POIs is wanted.
- Cross-change sequencing — archive after `style-profiles-subset` (*Layer
  registry*) and `tile-asset-versioning` (*Caching and API contract*), both
  complete and un-archived; their deltas are the base text of the
  requirements modified here.
