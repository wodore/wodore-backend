# Design: map-style-templates

## Context

Everything below was read in code on `main` at `0faf422a13` (PR #576 + PR
#605) and — where marked *lane* — introspected read-only on the icon lane
database `unusual_peacock` (migrated, synced, 441,940 public+active
geoplaces) or probed against the lane Martin (`:5279`) on 2026-12-07.
Frontend facts are from `wodore-frontend-quasar` at `origin/main`
(`65e2b7549`; the local checkout is on another branch, so files were read
with `git show origin/main:<path>`).

### The stored documents

* Ten POI overlays × two profiles = **20 inline documents** in
  `MapLayer.style` (`medium/full`: 4 layers, ≈ 5.9–6.2 KB each;
  `medium/subset`: 2 layers, ≈ 1.6–1.8 KB each), none with a parameter
  (*lane*). Per profile they are **identical modulo the group name and the
  three band numbers** `min_zoom` (5 / 9 / 13), `cluster_max_zoom`
  (7 / 9 / 11), `max_label_zoom` (11 / 11 / 13) (*lane*, pairwise
  comparison after substituting the group name). None of the twenty carries
  an editor comment key.
* All twenty come from ONE builder: `seed_lib.amenity_overlay_style(spec)`
  and `amenity_overlay_style_subset(spec)` over the ten
  `seed_lib.AMENITY_OVERLAYS` specs; `map_seed._amenity_overlay_layers()`
  turns them into catalog entries, and `_seed_layer()` writes them with
  `MapLayer.objects.update_or_create(slug, spec, profile,
  defaults={…, "style": …})` — **every re-seed overwrites every copy**
  (and every other seeded field: name, description, config, legend links),
  bumping `modified` and therefore every `?v=` token on every deploy.
  `update_or_create` bypasses `clean()`; the seed therefore calls the subset
  walker and styl directly.
* `MapParameter` is a shared registry (slug, kind, default, constraints)
  linked per layer through `MapLayerParameter.default_override`. Today's
  links: `huts.icon_scale`, `accommodations.icon_scale`, `date`, nine
  `*.opacity` curves — **the POI overlays carry none** (*lane*).

### One grammar, but necessarily one source per group

A MapLibre layer has exactly one source, and the POI overlays cannot share
one: the tile URL carries the group and its band
(`{{env:MARTIN_TILE_URL}}/geoplaces/{z}/{x}/{y}.mlt?category_tree=<group>&fields=…&max_label_zoom=…&cluster_max_zoom=…`),
Martin clusters **server-side** in `get_geoplaces_for_tiles` per category
tree, sprite packs are generated **per contract group**
(`martin_sync._sprite_collections` → `/sdf_sprite/<group>`,
`/sprite/<group>`), and ids must be unique in the composed map style (the
frontend preserves overlay sources and layers **by id** across basemap
switches — `basemap-store.ts` `transformStyle`). What can be shared is
therefore the **layer grammar** (layers, paint, ladders, filters); what must
stay per group is a small set of **bindings**: source id `wd-<group>`,
sprite id `wd-sdf-<group>` (full) / `wd-<group>` (subset), sprite collection,
fallback icon `…:mono/amenity.<group>`, `category_tree`, and the tier zooms.

### What differs between the POI grammar and accommodations (*lane*, full profile)

Same four layers with the same ids modulo the plural `s`. The differences:

| Difference | accommodations | POI overlays | Bindable? |
| --- | --- | --- | --- |
| `category_tree`, sprite collection | `accommodation` (≠ slug) | = slug | yes — string bindings |
| fallback icon | `mono/amenity.accommodation.unknown` | `mono/amenity.<group>` | yes — `icon_root` |
| icon-size ladder | clusters + `-selected-icon`: the POI stops × multiplier; raw layer 0.1 / 0.3 / 0.55 / 0.75 / 1.0 / 1.25 | 0.12 / 0.22 / 0.32 / 0.4 / 0.48 / 0.56 everywhere (scaled down 2026-12-07) | yes — a binding may hold the ladder expression |
| icon size parameter | `{{accommodations.icon_scale}}` multiplier on the three icon ladders (`-clusters`, `-selected-icon`, raw layer) | baked | yes — a parameter token in the template |
| collision exemption | `icon-overlap: always`, `icon-ignore-placement: true` on clusters + raw | absent | yes — **optional** binding (`null` removes the property) |

Transport (`transport-stops`) is genuinely different: Transitland passthrough
source (`promoteId: onestop_id`), a primitives band, two icon bands with
mode-colour `case` chains, label layers with mode sort keys, and a
full-vs-subset structure that is not a trimming (9 vs 6 layers). Huts carry
availability day strips. Neither is a candidate for the POI template.

### How a document is served, versioned and validated today

* `api.get_map_style` — `pick_variant` → env gate → basemap composition
  (`basemap_composition`, presence blocks) → `consumed_versions` digest →
  render-cache lookup (`_style_cache_key`: row pk, spec, `modified`, digest,
  registry epoch) → `resolve_style` (strip `//` comments → env substitution
  → parameter resolution unless `mode=tokenized` → URL absolutization) →
  `inject_asset_versions` (`?v=` on Martin sprites/glyphs/tiles) →
  `_inject_serving_metadata` (`wd:version` = the row's `modified`).
* `style_version()` (the `?v=` token) folds row pk, spec, `modified`, the
  consumed asset-version digest, the env-registry epoch and — for basemaps
  — the presence blocks' inputs and `STYLE_COMPOSITION_REVISION`.
  `catalog_version()` aggregates `max(modified)` + count over every
  serialized model; `_layer_version()` does the same per slug. The module
  documents that `modified` "proved unreliable as a change signal … on
  `update_or_create`", which is why the registry epoch is content-derived.
* Validation runs on the **stored** document in six places:
  `MapLayer.clean()` (structure → parameter tokens → subset walker → styl),
  the seed gate, the `validate_map_styles` sweep, `dump_map_styles` (walks
  the seed's `LAYERS` definitions **in code — no database**; resolves
  parameter tokens with seed defaults; one file per
  `{slug}--{spec}--{profile}`; styl + `@maplibre/maplibre-gl-style-spec` in
  the CI `map-style-spec` job, which has no database), the admin live
  preview (`preview.py`), and the sprite/font watcher
  (`tile_assets._active_authored_styles()` reads
  `MapLayer.objects.filter(is_active=True, style__isnull=False)` — a layer
  without an inline `style` is **not probed**; `_external_referenced()`
  walks `layer.style` for external URLs the same way).
* The subset whitelist (`validation.py`, revision 0.1): layer types
  raster/circle/symbol; symbol layout `icon-image`, `icon-size`,
  `icon-allow-overlap`, `text-field`, `text-font`, `text-size`,
  `text-anchor`, `text-offset`; operators `get`, `has`, `match`, `case`, `in`,
  `==`, `>`, `!`, `interpolate` (zoom or `get` input), `literal` — **no `*`,
  `all`, `any`, `>=`**; standalone `{{param}}` token nodes are valid values.

### Parameters and the frontend's tokenized path

* The frontend fetches **one document per overlay** from the catalog entry's
  `style_url`; it appends `mode=tokenized` **only when the entry lists
  parameters** (`map-catalog-store.ts`: `tokenized = layer.parameters.length
  > 0`), resolves tokens client-side, and validates the *resolved* document
  with the style-spec validator.
* Parameter overrides are stored **per overlay** (`parameterValues[
  overlayName][paramSlug]`; `setParameterValue(overlayName, …)`,
  `applyOverlayParameters(overlay)`). There is **no global level** in the
  frontend today — the "user global override" of the resolution order is a
  sentence in `models.py` ("user levels ship with the preferences lane").
  Ten overlays linking one parameter therefore show ten independent
  controls, each persisted per overlay.
* `resolveTokens` (`services/map-catalog.ts`) substitutes **values only** —
  object keys are kept (`resolveNode`: `Object.entries(...).map(([k, v]) =>
  [k, resolveNode(v, values)])`). Source ids are object keys.
* The frontend clamps every style layer's `minzoom` **up** to the catalog
  row's `min_zoom` (`catalog-mapping.ts` `clampMinZoom`, applied to the
  resolved and the tokenized document).
* The type filter applies `map.setFilter(layerId, expr)` to every layer in
  `config.filters[].mapLayers` (`overlay-config-store.ts`) — it **replaces**
  the authored filter, and writes `null` on "select all"; it is re-applied
  for every saved preference (reload, overlay activation, basemap switch).
  For the POI overlays `mapLayers` lists `wd-<group>-clusters`,
  `wd-<group>-selected`, `wd-<group>-hover` and `wd-<group>` (the
  accommodations overlay likewise): the hover plate (backend #632) is
  listed beside the icon layers it lifts, or it keeps the authored filter
  while they are filtered. (Read from code; not reproduced on
  a live map in this phase.)
* Presence: `utils/basemap-presence.ts` derives a family's always-replace
  namespace from the overlay's catalog slug (`wd-basemap-<slug>-*`,
  `presenceLayerPrefix`) — hiding works for any new family without a change.
  But `PRESENCE_FAMILIES = ['accommodations', 'transport-stops']` is a
  hard-coded list ("add a family here when it gains a presence") that
  drives `hasBasemapPresence` → `noFade` in `WdOverlayControl.vue`: an
  overlay of a family **not** in that list gets the generic zoom fade while
  toggling against its solid passive twin — the documented 2026-11-26
  "overlays are transparent" owner report. New presence families therefore
  need a **one-line frontend change per family, deployed before or with the
  presence rows**.
* Sprites: the overlay sprite guard (`WdOverlayControl.vue`
  `ensureOverlaySprites`) documents that MapLibre admits **one sprite id per
  URL**; same id + same URL is left alone, a second id for the same pack
  needs the image-sharing workaround the transport presence requires.

### Importance — what the value means

* `GeoPlace.importance` (0–100) is computed at OSM import from the kind's
  `importance_range = (min, base, max)` in `geometries/config/osm_*.py`
  plus tag bonuses (name, wikipedia/wikidata, website, phone, …). It rides
  every geoplaces tile (`fields=…,importance,…`); a cluster feature carries
  the **maximum** member importance. `get_geoplaces_for_tiles` has no
  importance *filter* parameter — `&min_importance=60` is ignored (*lane*:
  identical tile bytes). It does take `importance_threshold` (default 50)
  and `cluster_low_zoom_offset` (default 2), which shape the transition
  zone: `z <= cluster_max_zoom` everything is clustered;
  `cluster_max_zoom < z <= cluster_max_zoom + offset` places with
  `importance >= importance_threshold` are raw while the rest stay
  clustered; above that everything is raw.
* Distribution on the lane (public+active places, grouped by the kind's
  parent):

  | group | n | avg | min–max | ≥ 50 | ≥ 60 | ≥ 70 |
  | --- | --- | --- | --- | --- | --- | --- |
  | automotive | 100,961 | 14.2 | 10–50 | 1,329 | 0 | 0 |
  | tourism | 107,458 | 26.7 | 10–70 | 9,815 | 2,763 | 1,031 |
  | restaurant | 55,596 | 49.5 | 20–80 | — | — | 5 |
  | groceries | 54,585 | 41.4 | 5–70 | 20,052 | 6,522 | 1 |
  | utilities | 23,581 | 26.0 | 15–58 | 25 | 0 | 0 |
  | health_and_emergency | 21,766 | 53.8 | 25–75 | 14,466 | 6,490 | 986 |
  | shopping | 9,452 | 36.9 | 20–65 | 270 | 101 | 0 |
  | outdoor_services | 7,210 | 61.8 | 20–85 | 5,846 | 5,007 | 3,092 |
  | finance | 5,430 | 38.0 | 15–60 | 2,148 | 995 | 0 |
  | services | 5,260 | 35.6 | 15–50 | 201 | 0 | 0 |

  By kind: `automotive.parking` 83,567 places avg 10.9 (max 35);
  `tourism.information` 77,953 avg 20.6 — real boards sit at 15–38, the six
  at 62–70 are museums carrying `information=guidepost` (tag bonuses);
  `health_and_emergency.hospital` 437 avg 70.1 (70 % ≥ 70), `.pharmacy` avg
  58.8, `.fire_station` avg 55.5 (6.8 % ≥ 70), `.doctor` avg 50.7;
  `tourism.museum` avg 62.9; `outdoor_services.bike_rental` avg 68.1;
  `finance.atm` avg 17.0. **Importance is mostly a within-kind completeness
  signal, not a cross-kind prominence signal** — which bounds what a
  threshold can express (D6).

### Tooling facts established for this design

* **Authoritative validator** — probes were run against the backend's CI
  pin `@maplibre/maplibre-gl-style-spec@26.4.4` **and** the frontend's
  `origin/main` version `26.11.0` (`package.json` `^26.11.0`; the local
  checkout has older versions installed); verdicts are identical. A zoom →
  importance `step` **nested inside a filter** passes
  (`["all", ["==", ["get","count"], 1], [">=", ["get","importance"],
  ["step", ["zoom"], 65, 11, 50, 13, 30, 14, 0]]]`, also with the full raw
  layer around it); legacy `["<=", "zoom", 11]` is accepted alone but
  rejected when mixed with expression syntax; an icon-size `case` selecting
  between several zoom ladders is **rejected** ("Only one zoom-based step or
  interpolate subexpression may be used in an expression"). The backend pin
  trails the frontend (AGENTS.md: "pin its version WITH the frontend
  dependency") — a pre-existing drift to close separately.
* **MapLibre GL JS runtime** (6.14.0 and the frontend's 6.20.0 dist read
  alike): a layer's filter is compiled once per layer and evaluated per
  feature with `new EvaluationParameters(this.zoom)`, where the worker's
  `zoom` is `tile.tileID.overscaledZ`. A vector source always reparses
  overzoomed tiles — `VectorTileSource` hard-codes `reparseOverscaled =
  true`; it is not a style-spec property — so under overzoom the filter's
  `["zoom"]` is the **floored view zoom**, not the data tile's zoom. A
  filter gate may therefore key on stops above the source's `maxzoom`; the
  documented example flattens at z14 by choice. (An earlier draft claimed
  the opposite; corrected on review.)
* **styl v0.0.6** (the CI binary, downloaded and run locally): accepts the
  documented gated document and the resolved multiplier shapes; see D9.
* **Martin**: comma lists merge sprite packs (`/sdf_sprite/restaurant,tourism.json`
  → 48 icons, both packs; the ten POI groups → one 24.8 KB sheet) and widen
  the tile filter (`category_tree=restaurant,tourism` → one tile, 736 B vs
  389 B for one group) — the basis of the combined-presence option in D5.
* **Binder prototype**: ≈ 0.45 ms per bind of a 5,955-byte document.
* No `MapParameter` slug starts with `layer.` (*lane*); `MapParameter` has
  no `clean()` today and the seed's `update_or_create` bypasses model
  validation, so a reserved-prefix rule needs the seed gate too.
* Whether staging/prod run `map_seed` automatically at deploy is not
  visible from this repo (deployment lives in burginfra);
  `style-profiles-subset` design D7 records "the standard release order"
  as `migrate` → `map_seed`. To be confirmed (Open Questions).

## Goals / Non-Goals

**Goals**

* One shared document per profile for a layer family, referenced by many
  layer rows (the owner's FK), with the per-group specifics in data.
* No client-visible change for the overlay conversion: same endpoints, URLs,
  document shapes, layer and sprite ids, caching contract.
* Hand edits survive re-seeds and deploys — to templates, to inline styles
  **and to the per-group bindings**; code-side improvements still reach
  untouched rows.
* A clear split between user-facing knobs (parameters) and admin-only values
  (bindings).
* The same mechanism for the POI presence, with the smallest possible
  frontend coordination (one list entry per family).
* Parity on conversion: the bound POI documents equal today's, except for
  the deliberately added icon-size multiplier.

**Non-Goals**

* Client-side binding tokens; any frontend change for the overlay
  conversion; a frontend global-parameter level.
* A seed-ownership model for non-style fields (`config`, names, legends) —
  the same fingerprint mechanism can be extended later.
* A new server-side `min_importance` tile parameter and kind-level
  prominence (follow-ups, D6).
* User-facing visibility zooms (needs a frontend change, D3).
* Converting transport, huts, basemaps or accommodations to templates in
  this change (D4); accommodations joins in a follow-up.
* A combined one-source POI presence block (D5, follow-up with a frontend
  PR).
* Persisted validation state on templates (enforced at save/seed/CI; derived
  indicator in the admin only).
* Closing the validator pin drift between backend CI (26.4.4) and the
  frontend (26.11.0) — named as a follow-up.

## Decisions

### D1 — A first-class template row plus per-layer bindings

**Options**

* **A. Shared complete document, plain FK.** `MapLayer.style` becomes an FK
  to a `MapStyle` row holding one complete document shared by many layers.
  Rejected: the POI groups need per-group sources, sprites, ids and tile
  parameters (see Context), so one complete document cannot serve ten
  groups; it would force either one merged source (breaks per-group
  toggling) or post-hoc renaming — bindings in disguise.
* **B. First-class template row + per-layer bindings (recommended).** The
  shared row holds the grammar with binding tokens; each layer row carries
  its values.
* **C. Code-only template.** Keep the `seed_lib` builders, only stop
  overwriting stored styles. Solves seed ownership, not "edit once in the
  admin" or the FK; every stored copy still has to be edited by hand.
  Rejected as the mechanism; its ownership half is adopted (D7).
* **D. Template + bindings materialized into `MapLayer.style` at seed
  time.** Serving stays untouched, but the row's document becomes a derived
  copy: it drifts from the template unless every writer re-renders, hand
  edits on a copy are lost on the next render, and ownership of the row's
  `style` becomes ambiguous. Rejected in favour of serve-time binding (D2).

**Decision — option B.**

```text
MapStyleTemplate (TimeStampedModel)
  slug               CharField(100)      "poi-overlay", "poi-presence"
  profile            full | subset       unique (slug, profile) — the layer key
  name               CharField(100)      admin label (not served)
  description        TextField           admin note (not served)
  document           JSONField           the template (binding/parameter/env tokens allowed)
  bindings_schema    JSONField, nullable {key: {type, default?, min?, max?, description?}}
  version              CharField(16)       rules version (style-spec release / subset revision)
  styl_ignored_rules JSONField, nullable as on MapLayer today
  seed_digest        CharField(64)       ownership marker written by map_seed (D7);
                                         DB default empty — the previous image
                                         inserts rows on this schema (D8)

MapLayer
  style_template     FK → MapStyleTemplate, null, blank, PROTECT, related_name="bound_layers"
  style_bindings     JSONField, nullable per-row binding values (validated against the schema)
  seed_digest        CharField(64)       ownership marker for the row's seeded style content (D7);
                                         DB default empty, as on the template
```

* The style-source constraint becomes three-way: exactly one of `style`
  (inline), `style_url` (external), `style_template` (bound) is set;
  `style_bindings` is allowed only on bound rows; a bound row's `version`
  is empty (DB check — the rules version is the template's). Inline and
  bound rows are mutually exclusive by construction, so "who owns this
  document" is always unambiguous: **bound ⇒ the template owns the
  document; inline ⇒ the row does.**
* The template's `profile` must equal the row's (`clean()`, seed gate,
  sweep). A family therefore has **one template row per profile** —
  `poi-overlay/full` and `poi-overlay/subset` are the owner's "2 styles
  only (normal and subset)".
* The rules `version` and `styl_ignored_rules` live on the template; bound
  rows keep `MapLayer.version` empty and the catalog reports the effective
  value (the template's) — the entry's `version` does not change for
  converted rows.
* Bindings are stored **per row** (like `config`, `anchors`), not per slug:
  the full and the subset row of a group carry the same values today, but a
  profile-specific value needs no extra machinery.
* Deleting a template that layers still reference is blocked (PROTECT); an
  unused template is simply deleted. No `is_active` flag — availability is
  the layer's `is_active`.

### D2 — Bind server-side when the document is served

**Options**

* **A. Server-side binding in every read path (recommended).**
  `MapLayer.effective_style()` returns the inline document, the bound
  template, or `None` (external). The style endpoint, catalog tokens,
  presence composition, asset-version consumption, env gating, validation,
  the dump and the watcher/verifier probes read the effective document.
  Clients keep receiving complete documents at the same URLs; tokenized
  mode carries only parameter tokens, as today.
* **B. Ship `{{layer.*}}` tokens to the client** (new namespace in the
  frontend's `tokenizedStyle` walk). Rejected: the frontend resolver does
  not substitute object keys (source ids are keys); tokenized documents are
  fetched only for layers that declare parameters, so a second trigger is
  needed anyway; every consumer — the Leaflet fallback included — would
  have to learn the namespace; tokenized documents would stop being
  complete-after-parameter-resolution and client-side validation would
  fail at runtime instead of at save.
* **C. Hybrid** — identity bindings server-side, tweakable numbers
  client-side. This is not a separate option: client-resolvable knobs are
  exactly what parameters already are.

**Decision — option A.** Pipeline order becomes **bind → strip comments →
env substitution → parameter resolution (resolved mode) → URL
absolutization → asset-version injection**; binding runs first so sprite
and tile URLs are concrete for `consumed_versions`.

Read sites that switch to the effective document (all in
`server/apps/basemaps/`): `models.py` (`clean`, `missing_env`,
`_has_external_sources`), `api.py` (`style_version`, `_resolved_entry`
via `_style_url`, `get_map_style`, `basemap_composition`, `_style_cache_key`,
the per-style digest, `_layer_version`, `catalog_version`'s model list,
`_inject_serving_metadata` — `wd:version` for a bound row is the later of
the row's and the template's `modified`), `tile_assets.py`
(`_active_authored_styles` — otherwise the POI sprite packs stop being
probed and a regenerated sheet would not rotate `?v=` — and
`_external_referenced` — otherwise an external URL that exists only in a
template stops being verified), `admin.py` (pretty-printed document,
`style_kind`, serving URL), `preview.py`, `dump_map_styles.py`,
`validate_map_styles.py`. Every queryset that feeds them
(`_prefetched_layers`, `get_map_style`, `basemap_composition`'s `.only(...)`,
`_layer_version`, `_active_authored_styles`, `_external_referenced`)
selects `style_template` and the binding columns.

Cost — measured with a prototype binder on the real document (5,955 bytes):
≈ 0.45 ms per bind; an uncached catalog render binds every overlay entry and
every composed presence row (≈ 40 documents) ≈ 18 ms, the style endpoint one
document. Bound documents are therefore **memoized in the shared cache**,
version-keyed like every other cache in the module, by `(template pk,
template document digest, digest of the effective binding values,
BINDING_REVISION)` and with the style-body cache's TTL (`STYLE_CACHE_TTL`);
only the first render after an edit pays the walk. The effective values are
taken **after the schema defaults are applied**, so a changed default re-keys
the memo and the token exactly like a changed binding; the built-ins are part
of the key because they come from the row, not from `style_bindings` (two
presence rows with equal bindings and different `min_zoom` must not collide);
the template is keyed by content digest rather than `modified` for the reason
`style_version` does. The
style endpoint's render cache is untouched in shape.

### D3 — Bindings are admin-only, parameters are user-facing

* **Bindings** (`style_bindings`): per layer, admin-only, **never serialized
  to the API**, substituted server-side in both modes. They hold identity and
  tier facts — `category_tree`, `sprite_collection`, `icon_root`,
  `cluster_max_zoom`, `max_label_zoom` — and any optional structure the
  template chooses to make bindable (collision exemption, icon-size ladder,
  the raw layer's `raw_filter`, extra tile-URL parameters). The template
  declares them in `bindings_schema` (`type` string | number | integer |
  boolean | json; optional `default`, `min`, `max`, `description`), which
  gives typo safety, type checks and admin form hints without a new table.
* **Parameters** (`MapParameter` + `MapLayerParameter`): by construction
  user-facing — the catalog lists exactly the linked parameters and the
  settings UI renders them. They are shared across layers already: one
  registry row, many links, optional per-layer default override. A shared
  `poi.icon_scale` (number, 0.5–2, step 0.1, default 1 — the
  `huts.icon_scale` shape) linked to all ten full POI rows means **one
  parameter definition** to maintain; **what the user sees is ten
  per-overlay controls** with the current frontend (overrides are stored per
  overlay — Context). A single cross-overlay control needs the frontend's
  global-override level and is not delivered here.
* **Rejected: an "admin-only / hidden" flag on parameters.** It splits one
  mechanism in two and still needs the link (a parameter token must be
  linked to resolve in tokenized mode) plus catalog filtering; bindings
  already provide typed per-layer admin values, and a literal in the
  template is the all-layers admin value.
* **Which knobs, now**

  | Knob | User-facing? | Where | Why |
  | --- | --- | --- | --- |
  | icon size | **yes** (full rows) | `poi.icon_scale` parameter; the multiplier on every stop of the three icon ladders — raw layer `["*", 0.12, "{{poi.icon_scale}}"]`, count-scaled ladders `["*", 0.12, "{{poi.icon_scale}}", COUNT_SCALE]` (the `_cluster_icon_size(…, multiplier=…)` accommodations shape) | the owner's example; subset rows get **no** knob — `*` is not whitelisted and a `case` between ladders is rejected by the validator |
  | min / max zoom ("when to show") | **no, deferred** | `MapLayer.min_zoom` (binding `{{layer.min_zoom}}`) | `minzoom` accepts a number so a whole-node parameter token *would* resolve in both modes, but the frontend clamps `minzoom` up to the catalog floor (a user value below it is silently undone), a lower floor exposes cluster features below the server clustering ceiling, and per-group user ranges need per-link constraints that do not exist |
  | label toggle, label size, max zoom | candidates, deferred | — | same frontend dependencies; a follow-up once the clamp is parameter-aware |
  | halo ladders, text sizes, opacities, cluster ceiling, label zoom, sprite/icon identity | no | template literals / bindings | admin-only by design |
  | importance gate | no | `tile_extra_params` / `raw_filter` bindings, default off (D6) | admin-only |

### D4 — Specials opt out by detaching; scope of the shared template

* **Opting out** = the row owns an inline document: an admin action
  **Detach from template** copies the currently bound document into the
  row's `style`, clears `style_template` and `style_bindings`, and records
  the template's `version` **and `styl_ignored_rules`** — the layer keeps
  rendering identically and becomes independently editable. Opting in =
  choose a template and fill the bindings (or `map_seed --force-styles`).
  **A detached row stays detached across re-seeds and deploys**: the seed
  never changes a row's style-source kind on its own (D7). The admin hides
  the inline editor for bound rows and the binding editor for inline rows.
* **Accommodations** — options: (a) **out of this change**, stays inline,
  joins in a follow-up; (b) in now. **Recommendation (a).** Its grammar is
  the POI grammar (table in Context) and every difference is bindable, but
  two of them are owner questions rather than mechanics: is the larger
  icon-size ladder intentional, and is the z11+ collision exemption
  wanted? Converting the ten POI overlays with a parity check against
  today's documents keeps this change small and provably invisible; when
  accommodations joins it binds its own ladder and exemption and adopts the
  shared `poi.icon_scale` (retiring `accommodations.icon_scale` — a saved
  user preference keyed by that slug would be lost, which is why it is an
  explicit owner decision).
* **Transport and huts stay inline.** Transport keeps its two documents
  (a template pair bound by one layer each would share nothing); it only
  benefits from seed ownership (D7). Huts are availability-specific.
* **POI-only.** The shared template does not try to cover huts or
  accommodations in this change.

### D5 — Presence: one shared template, one row per family

**Options**

* **A. Shared presence template + one presence row per family
  (recommended for this change).** `poi-presence` (full profile only, like
  today's presence rows — the block carries SDF halo paints and
  `symbol-sort-key`) is bound by one `role=presence` row per POI family
  (`<family>-presence`). The row slug ends in `-presence`, so the family is
  an explicit binding (`family` = `restaurant`): source
  `wd-basemap-{{layer.family}}`, layer ids `wd-basemap-{{layer.family}}-*`
  (the always-replace namespace the frontend derives from the overlay slug),
  sprite entry **reusing the overlay's sprite id `wd-sdf-{{layer.family}}`**
  (the accommodations-presence precedent; MapLibre admits one sprite id per
  URL — same id + same URL is simply left alone, a second id would need the
  image-sharing workaround the transport presence requires). Composition
  stays the explicit per-basemap opt-in `presence_layers`; the seed wires
  the chosen groups into the three wodore vector basemaps.
  **Frontend coordination — two edits per family**, both deployed **before or with** the presence rows: hiding is slug-derived and needs nothing, but each new family must be added to `PRESENCE_FAMILIES` (`utils/basemap-presence.ts`) or the overlay fades against its solid twin (Context), and its presence layers (`<prefix>icons`, `<prefix>labels`, click floor − 1) must be claimed by the amenity selection entry (`src/selection/map-layer-ids.ts` + `entries/amenity`) or the passive icons render but are dead on tap — accommodations and transport are hard-coded there today (owner 2026-11-26: a click on a passive icon opens the same place the overlay's popup opens). The presence tile URL mirrors the overlay's (same `category_tree`, `fields`, `max_label_zoom`, `cluster_max_zoom`, `cache_ttl_days=1`, and the same `tile_extra_params`), so toggling the overlay reuses the tiles the presence already fetched and an A′-gated overlay agrees with its presence. Runtime cost: one sprite pack per composed family at basemap
  load (json + png + `@2x`, a few KB each) and one tile stream per family
  from its floor. Icons always draw, so the floor decides the density:
  restaurant (55.6k places) and health_and_emergency (21.8k) at z12 means
  every icon of a city district on screen — the floors are an owner
  decision to verify visually on staging (Open Questions).
* **B. One combined block for all POI groups.** One source with the
  comma-joined `category_tree` and one merged sprite (both verified on the
  lane Martin) — the cheapest runtime (1 sprite + 1 tile stream). But the
  always-replace namespace is all-or-nothing: `wd-basemap-poi-*` cannot hide
  one group when that group's overlay is toggled on, so the small passive
  icons would stay under the interactive icons until the frontend filters
  the combined layers per active group. **Follow-up with a frontend PR.**
* **C. Status quo** (hand-authored per family) — the same N-documents
  problem. Rejected.

**Decision — option A**, template now; which families are composed is an
owner decision (Open Questions). Starting set proposed: tier A (restaurant,
health_and_emergency, outdoor_services) — the groups with the early floors —
zoomed-in only, mirroring the accommodations presence contract (icons always
draw and never claim space, labels claim and declutter each other, placed
below the keeper-label band). Subset basemaps stay uncomposed.

### D6 — Importance-gated visibility: data-only options, off by default

**What a threshold can and cannot express.** Within a group whose kinds have
distinct ranges it works: `health_and_emergency` at ≥ 65 until z11 keeps
hospitals (70 % of them), clinics, mountain rescue, police and the top
pharmacies and drops most doctors, dentists and opticians; at ≥ 50 until
z13; nothing from z14. Across kinds it does not: `tourism.information`
boards with tag bonuses reach 70 — above the average museum (62.9) — so a
tourism gate would keep boards and drop museums. "Hospital early,
information board late" across groups is a **kind-level prominence** question
(a per-kind zoom floor in category data, enforced by the tile function) — a
separate change.

**Mechanics — options**

* **A′. The tile function's existing parameters, as bindings (recommended
  first experiment).** `get_geoplaces_for_tiles` already gates by
  importance in its transition zone through `cluster_max_zoom` and
  `importance_threshold`: e.g. `cluster_max_zoom=9&importance_threshold=65`
  keeps everything clustered through z9, shows places with importance
  ≥ 65 raw from z10 while the rest stay in clusters through z11 (the
  transition zone is `cluster_max_zoom` + the default offset 2), and
  everything raw from z12 — **no frontend dependency, both profiles,
  immune to the client's `setFilter`**. The template appends an optional
  string binding `tile_extra_params` (default `""`, so the seeded URLs
  are byte-identical to today's) to the tile URL. **Only parameters the
  frontend forwards on cluster clicks may be used**: its
  `FORWARDABLE_CLUSTER_PARAMS` (`src/selection/cluster-behavior.ts`) is
  `importance_threshold`, `cluster_max_zoom`, `cluster_radius_m`,
  `cluster_ref_zoom`; `cluster_low_zoom_offset` is accepted by
  `/v1/geoplaces/near` but not forwarded, so using it would desync a
  clicked cluster's members (the invariant of openspec `geoplaces-near`)
  until the frontend forwards it (follow-up). Semantics differ from a
  filter: gated places stay **clustered** (cluster icons keep standing in
  for them) instead of vanishing; a parameter value is its own tile-cache
  namespace (cold once per change). **Enabling A′ is a binding on three
  rows per family**: the family's full overlay row, its subset twin AND
  its `<family>-presence` row — the presence tile URL mirrors the
  overlay's (D5) so the two share the tile cache and agree in the
  transition zone; set on the overlay rows alone, the presence stays
  ungated and the passive icons disagree with the overlay.
* **A. Zoom × importance filter on the raw-icon layer (style-level).** The
  raw layer's `filter` is the binding `raw_filter` (type `json`) with
  today's count filter as the schema default; a gated layer binds e.g.
  `["all", ["==", ["get","count"], 1], [">=", ["get","importance"],
  ["step", ["zoom"], 65, 11, 50, 13, 30, 14, 0]]]`. Passes styl v0.0.6 and the maplibre validator (both pins) and renders in MapLibre GL JS in floored-view-zoom steps (Context).
  Limits: (1) the frontend's type filter **replaces** the authored filter on
  every `mapLayers` layer, so the gate is wiped after any type-filter
  interaction and on every reload with saved filter preferences — enabling
  it is **gated on a frontend PR** that composes `["all", <authored
  filter>, <type filter>]`; (2) full profile only (no `all`/`>=` in the
  subset whitelist; zoom-in-filter untested on the fallback engine) — the
  subset twin keeps today's static filter; (3) hides icons only, tiles are
  unchanged; (4) thresholds are per-group data that must be chosen against
  real distributions.
* **B. New server-side `min_importance` tile parameter.** Does not exist; it
  would be a new query parameter of `get_geoplaces_for_tiles` and
  `geoplaces_cluster_membership` (click parity), a Martin query-param
  registration, a `VERSIONED_TILE_SOURCES["geoplaces"]["revision"]` bump
  (rotates every geoplaces tile URL once) and per-value tile-cache
  namespaces. Immune to client filters, both profiles, applies to cluster
  membership too; zoom dependence only through zoom-banded sources or a
  second ladder parameter inside SQL. Largely subsumed by A′ for the
  "important places early" case.
* **C. Kind-level prominence** (per-kind zoom floor/rank in category data +
  tile function) — the right tool for cross-kind prominence; larger change.

**Decision.** Ship **both data-only hooks, disabled**: `tile_extra_params`
(A′) and `raw_filter` (A, default = today's count filter) in the
`poi-overlay` schemas, nothing bound in the seed. **Try A′ first** on
staging for one group (proposal: `health_and_emergency`, `cluster_max_zoom`
9 + `importance_threshold=65`) — it is a binding change with no frontend
dependency and only forwarded parameters; use A only where places should
vanish rather than stay clustered, and only after the frontend
filter-composition PR. Do **not** implement B in this change; treat C as
the answer to kind prominence. The documented A example is
`65 / 50 / 30 / 0` with 0 from z14 — a choice: the filter zoom keeps
stepping above the source's `maxzoom`, so a later stop could hide more;
the example hides nothing once every place is raw, and a test pins it.

### D7 — Seed ownership by content fingerprint

**Options**

* **A. Locked flag** on templates; the seed skips locked rows. Needs
  discipline: forgotten → edits lost; flipped too early → code-side
  improvements never arrive.
* **B. Seed owns templates only** (never writes a row's inline `style`).
  Protects inline styles trivially, but also stops code-side fixes to
  huts/transport/basemap styles from reaching staging and production via
  re-seed — today's delivery path for those. A regression unless every
  seeded style becomes a template.
* **C. Content fingerprint everywhere (recommended).** The seed records
  what it wrote and overwrites it on re-runs only while it is untouched
  since the last seed; everything else is reported and left alone.

**Decision — option C.**

* **What is fingerprinted.** On a template row: `seed_digest` over the
  canonical JSON of `{"document": …, "bindings_schema": …}` — a schema-only
  edit (a new default, a widened `max`) is a customization too and is
  reported instead of being silently reverted (a customized template is left untouched
  **as a whole row** — document, `bindings_schema`, `version`, ignore list —
  schema and version describe the document they were seeded with). On a
  layer row: `seed_digest` over the canonical JSON of the row's seeded
  style content, `{"style": <inline style or null>, "bindings":
  <style_bindings or null>, "template": [slug, profile] | null}` — so a hand edit
  to a binding (the per-group values the owner wants to keep apart from the
  grammar) survives exactly like a hand edit to a document. The template
  identity is part of the fingerprint (review round 3, S4): a row is
  seeded as *bound to this template with these bindings*, so a curator
  re-binding it to another template is customized like any edit, while an
  untouched row follows a seed-side change of template and is re-bound.
  Fingerprints and seed comparisons run over the number-normalized
  canonical form (integral floats read as integers — review round 3, B1):
  the admin editor's JSON round-trip writes `5.0` as `5`, and a stored
  document that differs from the seed in number form only is the seed's
  document, not an edit.
* **Rule.** Overwrite only while the stored content still hashes to the
  recorded digest; otherwise report *customized — left untouched*.
  `map_seed --force-styles` reclaims (and is the only way the seed rewrites
  a customized style).
* **Style-source kind is never changed behind the owner's back.** Stored
  inline + seed bound (a detached row): left untouched and reported as
  *detached*, unless `--force-styles` re-attaches it — its `style`, `version` and `styl_ignored_rules` are all left untouched. Stored bound + seed inline (a rollback / redeploy): treated like a first run — claimed.
* **Digest-less rows.** A row with no recorded digest (fresh database, or the first run after PR A) is written and claimed **exactly as every deploy does today**, digest recorded; protection starts with that run. For the twenty POI overlays the run additionally reports rows whose stored document differs from the committed reference fixture (the parity fixture, D9) — "differs from the seed's reference: hand edit, or seeded by an older release?" — so an operator can tell the two apart and re-apply a hand edit before PR B converts. (An earlier draft refused to claim such rows; that would have silently skipped the conversion of every row seeded before the 2026-12-07 icon-size change — dropped on review.)
* **No-op writes are skipped.** A `MapLayer` or `MapStyleTemplate` row is not saved when none of the seed's fields for it differ from the stored values (style content or any other seeded field); recording a digest on an otherwise unchanged row uses a query update, so `modified` does not move and no `?v=` token rotates (today every deploy rewrites every row and rotates every style URL — a cold CDN cache per deploy). The small registries (parameters, organizations, coverage, slots) keep today's behaviour.
* **Comparison is *stored vs. last seed*, never *stored vs. new seed***, so
  seed-time dynamic content (the transport palette read from live category
  colours) keeps flowing while the row is untouched. A customized transport
  template stops receiving palette refreshes — reported by the seed; the
  owner reclaims it or re-applies the colours by hand.
* **Customized templates and their bound rows.** The seed writes only the
  binding keys the **stored** template's schema declares, and reports any
  key the stored template needs that the seed no longer provides; it never
  removes a parameter link that the stored template's document references
  (today `_sync_parameters` deletes links outside the seed list). The same token rule applies when adding links: a parameter is linked to a row only if the row's stored document — inline, or the stored template of a bound row — references its token, so a customized unconverted row never shows an inert control. Either mismatch fails the seed **before any style is written** (two-phase:
  validate every template × binding document that is about to be written,
  then write) rather than half-updating the catalog.
* Non-style fields (name, description, `config`, legend, category links)
  keep today's behaviour — out of scope; the same marker can be extended to
  `config` later.
* Ownership after this change:

  | Content | Written by the seed | Hand edit survives? |
  | --- | --- | --- |
  | template row (`document`, schema, `version`, ignore list) | while untouched (fingerprint) | yes |
  | `style_bindings` of a seeded row | while untouched (fingerprint) | yes |
  | inline `style` of a seeded row | while untouched (fingerprint) | yes |
  | a detached row (inline, seed says bound) | never (reported) unless `--force-styles` | yes |
  | inline `style` of a curator-created row | never (not a seed row) | yes |
  | `config`, names, legends, links, parameter links | always (today) | no |

### D8 — API, versioning, caching, rollout

* **No API version bump.** `/v1/map/layers` entries are unchanged; adding a
  `style_template` slug field was considered and rejected (no consumer;
  additively addable later). `/v1/map/styles/{slug}.json` keeps its URL and
  shape: bound rows return complete documents; `mode=tokenized` never
  contains a binding token. `version` in the entry is the effective rules
  version — identical values for converted rows. The API snapshot is
  unchanged.
* **`style_version`, ETags and cache keys gain template inputs.**
  `style_version()` folds `template.pk`, `template.modified`, a content
  digest of the template document and of `style_bindings`, and a
  `BINDING_REVISION` code constant (the `STYLE_COMPOSITION_REVISION`
  pattern — the binder's semantics are a content input). `_style_cache_key`,
  the per-style digest, `_layer_version` and the presence inputs in
  `basemap_composition` fold the same; `catalog_version()` adds
  `MapStyleTemplate` to its model list. Content digests rather than
  `modified` alone, because the module already documents `modified` as an
  unreliable signal on `update_or_create`.
* **Slicing — three deployable PRs**, each independently revertible:
  * **PR A — mechanism (behaviour-neutral).** Schema, binder + memo,
    effective-document reads, validation, caching inputs, admin + detach,
    seed ownership (fingerprints incl. bindings, kind rule, no-op skip,
    two-phase writes, `--force-styles`), the parity fixtures committed.
    The seed still writes the POI rows inline; from this PR on, hand edits
    to any seeded style survive.
  * **PR B — conversion.** `poi-overlay` template pair + bindings,
    `poi.icon_scale`, parity test; the converting run respects D7.
  * **PR C — presence.** `poi-presence` + rows for the approved families,
    with the frontend `PRESENCE_FAMILIES` one-liner landed first or
    together.
* **Deploy order (each PR)**: `migrate` → `map_seed`. No `martin_sync` or Martin restart — tiles and sprite packs are unchanged, and the packs of newly composed presence families already exist because the overlays use them. PR A's first run overwrites hand edits made before it on every seeded style, as every deploy does today — export or compare customized styles first (`map_export_fixtures` covers basemaps; a shell dump covers the rest). PR A lands as two commits (A1 schema, binder, effective reads, caching; A2 ownership + admin/editor) in one PR, so each half can be reviewed on its own. Between `migrate` and `map_seed` the rows keep serving their inline documents (both style sources are valid for the new code).
* **Rollback** — ordered, because the constraints disagree in between: the
  three-way constraint rejects the previous code's seed (it would set
  `style` on rows that still carry `style_template`), and the old
  `style_xor_style_url` constraint rejects bound rows (neither `style` nor
  `style_url`).
  1. With this change's image still deployed: `app map_templates_materialize`
     — schema-neutral: every bound row gets its bound document as inline
     `style` (template `version` and ignore list), `style_template` and
     `style_bindings` cleared; the three-way constraint still holds. The
     seed fingerprint follows the content (review round 3, S3): a row that
     still hashed to its digest gets the digest of the inline document it
     receives, so a roll-forward without step 3 reads it as untouched and
     binds it again (0 detached); a customized row keeps its stale digest
     and reads as detached then (`--force-styles`).
  2. Deploy the previous image. It ignores the extra columns for reads and
     updates, and — `seed_digest` carries a DB default (review round 3,
     B2) — inserts layer rows on the new schema too: its seed deletes and
     re-creates `transport-stops [medium/full]` on every run, and its admin
     adds layers.
  3. Optional and **destructive**: `app map_seed` (previous code) rewrites every style with its own definitions — the previous code has no ownership rule, so customized templates and rows are lost (export them first). It is only needed to return to the pre-change seed state exactly; otherwise skip it and delete the orphan `*-presence` rows by hand (the seed never deletes rows). It leaves the fingerprints untouched while rewriting the styles, so a roll-forward AFTER this step finds every seed row stale: it needs `map_seed --force-styles`, or `app migrate basemaps 0018` first (the old schema, where the rows are claimed like a first run).
  4. Later, from a one-off job running this change's image while the old
     pods serve: `app migrate basemaps 0018`.
  The reverse of migration 0019 keeps a materializing backward step as a
  safety net (it must not be run while this image's pods are serving).
* **Lane databases** cloned from the shared template snapshot after PR B
  landed there carry bound rows; a lane on an older branch then serves the
  ten POI overlays without a document (old code ignores the template
  columns). Such lanes run `map_templates_materialize` with a current image,
  or rebase.
* **Frontend compatibility**: no ordering constraint with
  wodore-frontend-quasar#421 (it reads `icon_url`/`icon_color`). The ten
  full POI rows become parameterized, so the frontend takes the tokenized
  path for them — the accommodations/huts path today. PR C depends on the
  `PRESENCE_FAMILIES` one-liner (D5).

### D9 — Validation and CI follow the effective document

* **Binder** `bind_style(template, bindings)` is pure and unit-tested
  (whole-node, inline, keys, null removal, leftovers, formatting).
* **Template save** (`MapStyleTemplate.clean()`): token grammar — every
  `{{layer.*}}` is a built-in or declared in `bindings_schema`; then bind
  against every active bound layer and run the full per-profile stack on
  each bound document (structure, parameter tokens vs. that layer's links,
  subset walker, styl). With no bound layer yet, bind against the schema
  defaults; if required keys have no default, document validation is skipped
  with a warning (the seed re-validates against its bindings).
* **Bound layer save**: bindings ⊆ schema keys, type-valid, required keys
  present, profile match, effective document validated by the existing
  stack.
* **Renaming a binding key.** On template save, binding keys on bound rows
  that the new document no longer references are **stale**: they are pruned
  with a warning instead of rejected. Every key the new document references
  must still be provided by every bound row (directly or by default), so
  renaming a *required* key is a two-step edit — add the new key with a
  default, let the rows pick it up, remove the old one — or a bulk binding
  edit; there is no order in which a single save could otherwise pass.
* **Seed gate**: two-phase — every template × binding document that is
  about to be written is validated before the first style write (today's
  direct walker/styl calls), including the reserved `layer.` prefix check
  for parameters.
* **Sweep** (`validate_map_styles`, seeded test database): effective
  documents, plus schema checks; a bound document with a leftover binding
  token fails.
* **Dump** (`dump_map_styles`, **no database**): binds the **seed's**
  code-side templates with the seed's bindings — one file per seed-defined
  bound row (still 20 POI files) and the bound presence blocks — so styl and
  the pinned maplibre validator see exactly what a fresh seed serves. A
  template customized in a database is validated at its save only, exactly like a customized inline style today. `poi-presence` reaches the dump through the composed basemap documents of the families that bind it.
* **Serve-time guard**: any binder error while producing a bound document — a leftover binding token, a missing required key, a `null` in an inline or key position, a key collision (authoring errors that escaped the gates) — makes the layer unservable like an env-gated one, with one warning naming the layer and the reason; a bound **presence block** that fails to bind is left out of the composition with a warning and the basemap still serves (today a block without layers is skipped the same way). Binding keys stored on a row that the stored template does not declare are ignored at bind time (they are rejected at save and seed).
* **Parity fixture and test**: the twenty current documents are generated from `seed_lib` (pure, no database) and committed before the switch, with a `MANIFEST.sha256` beside them; `bind(template, bindings)` must equal them, compared as canonical JSON text (so `5` ≠ `5.0` is caught): subset documents exactly, full documents modulo the icon-size multiplier — every scalar stop `v` of the raw layer's `icon-size` becomes `["*", v, 1]`, every count-scaled stop `["*", v, COUNT_SCALE]` of `-clusters` and `-selected-icon` becomes `["*", v, 1, COUNT_SCALE]` (the `_cluster_icon_size(…, multiplier=…)` accommodations shape), nothing else differs. Integral floats are normalized by the binder (`minzoom: 5`, not `5.0` — `MapLayer.min_zoom` is a `FloatField`). `test_amenity_overlays.py` binds first and keeps every contract it pins today, with two mechanical changes: the count scale moves from index 2 to index 3 of a stop value, and the seed-entry identity assertions become template/binding assertions.
* **Gate sample**: the documented gated document (A example bound for `health_and_emergency`, parameter tokens resolved) is committed under `fixtures/styles/` so both CI validators check the gate shape on every run (the dump alone shows the gate off). Probed 2026-12-08: styl v0.0.6 `validate` and `@maplibre/maplibre-gl-style-spec` 26.4.4 and 26.11.0 all accept it (and the resolved multiplier shapes).

### D10 — Template syntax

* Token: `{{layer.<key>}}`, key grammar `[a-z0-9_]+` (snake_case). **Whole-node** tokens are
  replaced by any JSON value (scalar or subtree — a binding may hold an
  expression, like an `opacity-curve` default); **inline** occurrences
  inside longer strings and **object keys** take scalars only.
* Built-ins, read from the row: `layer.slug`, `layer.min_zoom`,
  `layer.max_zoom` — reserved, they cannot be declared or overridden. A
  `NULL` column is a `null` value: in a whole-node position it removes the
  node; in an inline or key position it is an error.
* Everything else comes from `style_bindings`, validated against the
  template's `bindings_schema` (unknown key → error; missing required key →
  error; type checked; `default` applied when absent). "Optional" means "has a default"; `default: null` is valid for any type (it is type-less), and a bound `null` is valid only where the schema declares that default; `min`/`max` apply to the numeric types (`number`, `integer`) only. `integer` takes a whole number — an `int`, never a `bool` (review round 3, S5): the zoom bindings `cluster_max_zoom`, `max_label_zoom` and `label_min_zoom` are integers because the tile function casts them `::int` (a `12.5` passed every gate and failed every tile of the overlay), and the values inside `tile_extra_params` are checked the same way (integers, except the float `cluster_radius_m`). Templates have no `spec` dimension — spec variants of a bound row bind the same template row (the POI overlays have a single `medium` variant today).
* **`null` removes the node** — the property or array element disappears.
  This is how optional structure is expressed without conditionals — e.g.
  the collision exemption (`"icon-overlap": "{{layer.icon_overlap}}"`).
  Where the default must be a concrete value rather than absence, the
  schema supplies it: the raw layer's `filter` is the binding `raw_filter`
  with today's count filter as its default (D6).
* **Formatting**: whole-node numbers that are integral floats become
  integers; inline numbers render without a trailing `.0` and booleans as
  `true`/`false`; two keys that collide after substitution are an error; a
  `json` binding's subtree is inserted as-is and is **not** re-scanned for
  binding tokens (one pass), while any parameter or environment tokens
  inside it are resolved by the existing pipeline afterwards. Editor
  comments (`//`-prefixed keys) pass through as today and are not scanned.
* The `layer.` prefix is reserved: parameter slugs must not start with it
  (`MapParameter.clean()`, the seed gate and a system check over existing
  rows); `unknown_tokens()` separates binding tokens from parameter tokens.
* Excerpt — `poi-overlay/full`:

```jsonc
{
  "version": 8,
  "name": "{{layer.slug}}",
  "sources": {
    "wd-{{layer.slug}}": {
      "type": "vector",
      "tiles": ["{{env:MARTIN_TILE_URL}}/geoplaces/{z}/{x}/{y}.mlt?category_tree={{layer.category_tree}}&fields=color,parent_color,parent_slug,category_identifier,importance,count,name,slug,elevation&max_label_zoom={{layer.max_label_zoom}}&cluster_max_zoom={{layer.cluster_max_zoom}}&cache_ttl_days=1{{layer.tile_extra_params}}"],
      "encoding": "mlt", "minzoom": "{{layer.min_zoom}}", "maxzoom": 14, "promoteId": "slug"
    }
  },
  "sprite": [{"id": "wd-sdf-{{layer.slug}}", "url": "{{env:MARTIN_TILE_URL}}/sdf_sprite/{{layer.sprite_collection}}"}],
  "glyphs": "{{env:MARTIN_TILE_URL}}/font/{fontstack}/{range}",
  "layers": [
    {"id": "wd-{{layer.slug}}-clusters", "minzoom": "{{layer.min_zoom}}", /* … */},
    {"id": "wd-{{layer.slug}}-selected", /* … */},
    {"id": "wd-{{layer.slug}}-selected-icon", /* … */},
    {"id": "wd-{{layer.slug}}", "minzoom": "{{layer.min_zoom}}",
     "filter": "{{layer.raw_filter}}",  /* schema default: ["==", ["get", "count"], 1] */
     "layout": {"icon-size": ["interpolate", ["linear"], ["zoom"], 7, ["*", 0.12, "{{poi.icon_scale}}"], 9, ["*", 0.22, "{{poi.icon_scale}}"] /* … */],
                "icon-overlap": "{{layer.icon_overlap}}", "icon-ignore-placement": "{{layer.icon_ignore_placement}}" /* … */},
     "paint": {"text-opacity": ["step", ["zoom"], 0, "{{layer.max_label_zoom}}", 1] /* … */}}
  ],
  "metadata": {"wd:slot_layers": ["wd-{{layer.slug}}-clusters", "wd-{{layer.slug}}-selected", "wd-{{layer.slug}}-selected-icon", "wd-{{layer.slug}}"]}
}
```

  Seed bindings per POI group (the former `AmenityOverlaySpec` band fields;
  name/description/order stay catalog fields on the row):

  | key | restaurant | groceries | utilities |
  | --- | --- | --- | --- |
  | `category_tree` | restaurant | groceries | utilities |
  | `sprite_collection` | restaurant | groceries | utilities |
  | `icon_root` | restaurant | groceries | utilities |
  | `cluster_max_zoom` | 7 | 9 | 11 |
  | `max_label_zoom` | 11 | 11 | 13 |
  | `min_zoom` (row column) | 5 | 9 | 13 |

### D11 — Admin and the live editor

The MapLayer change form today is a live editor: a CodeMirror JSON editor
for `style`, a basemap picker, a parameters panel and a MapLibre preview. On
every change (debounced) the browser POSTs the **unsaved** document to
`preview-live/`; the server lints it (styl, subset walker), resolves it
through the serve-time pipeline (env tokens; parameter tokens with the
panel's overrides winning over the row's values), composes it on the chosen
basemap and returns the resolved style for the map (`preview.py`,
`change_form.html`). Templates keep exactly that model — the server does the
binding, the browser only renders:

* **Template page.** CodeMirror on the template `document` (the
  `{{layer.x}}` tokens are visible as you type), a **"Preview as"** picker
  listing the bound layers (group × profile), a **Variables panel** — one
  row per key of `bindings_schema`: type, default and the subject's value,
  editable, like today's parameters panel — the basemap picker and the
  map. Each change POSTs the template text, the subject and the variable
  overrides; the server binds the template with the subject's bindings
  (overrides winning), lints the **bound** document, resolves and composes
  it. A token the subject does not provide is a lint error naming the token.
  A template with no bound layer previews against the schema defaults.
  Variable values tried here are preview-only until saved on the layer
  (an "apply to this layer" action is a nicety, not required).
* **Bound layer page.** No inline style editor. Instead: the template
  reference, a bindings editor (the variables), the bound document
  pretty-printed read-only, the basemap picker and the map. Each change
  POSTs the row id and the edited bindings; the server binds, lints,
  resolves and composes — the same "edit → see the map" loop as today, one
  level up.
* **What it does not do.** Editing the rendered document inside the
  template editor: the bound result is read-only, because there is no
  reverse mapping from a bound document back to template + bindings. A
  permanent tweak for one group is a binding change on its row; a
  structural one-off is **Detach** (the bound document becomes the row's
  own inline style, editable as today).
* **Known limitation — no admin path binds an EXISTING inline row.** The
  add form offers the template source for new rows only; an inline row
  that should become bound is bound by `map_seed --force-styles` (when
  the seed's definition for it is bound — the conversion path, D7) or
  stays inline. Detach is the one-direction admin action; a "bind to
  template" action on the layer row is a follow-up.
* Permissions and failure modes: the template preview requires `basemaps.change_mapstyletemplate` (the layer preview keeps `basemaps.change_maplayer`) — the endpoint resolves env secrets, so read-only staff get 403 as today. Lint findings of a bound document are reported by path (only JSON parse errors have template-editor line numbers). Deleting a referenced template is refused with a readable admin error, not a 500. Opting a **new, unsaved** row into a parameterized template stays a two-step save (parameter links exist only once the row has a pk) — pre-existing, unchanged.
* Read-only extras on the template page: the bound layers with links and the derived seed state.

## Risks / Trade-offs

- [A template edit breaks one bound layer] → the template save binds against
  every bound layer and validates each; seed gate, sweep and dump validate
  every bound document in CI.
- [A binding token reaches a client] → rejected at template/layer save,
  seed gate and sweep; a serve-time guard makes an affected layer
  unservable (logged) and an affected presence block skipped, instead of
  serving a broken document.
- [Stale body or token after a template edit] → token, render-cache key,
  style digest, per-layer and catalog ETags fold template pk + modified +
  content digests + `BINDING_REVISION`; the bound-document memo keys on the
  template digest and the effective binding values; tests rotate on a
  template edit with the bound row untouched.
- [POI sprite packs or template-only external URLs drop out of the
  watcher/verifier] → both read effective documents; tests assert a URL
  that exists only in a template is probed.
- [Seed claims an edit made before the deploy] → once, at PR A's first run, for every seeded style — identical to today's behaviour; the runbook exports/compares customized styles first, and POI rows that differ from the reference fixture are reported so a hand edit can be re-applied before PR B converts.
- [A customized row misses a code-side fix] → the seed reports every
  customized row; `--force-styles` reclaims deliberately; the admin shows the
  state.
- [A seed release changes binding keys while a template is customized] →
  the seed writes only keys the stored template's schema declares, never
  removes a parameter link the stored template references, and fails
  before any style write on a mismatch (no half state).
- [A detached row is re-attached by a deploy] → never without
  `--force-styles`: style-source kind changes are reported, not applied.
- [Renaming a required binding key deadlocks the admin] → stale keys are
  pruned with a warning; a required rename is a two-step edit or a bulk
  edit (D9).
- [Rollback breaks on the constraint hand-over or serves errors] → the
  schema-neutral materialize command runs first, with this image; the
  migration's materializing reverse is a safety net only; runbook order in
  D8.
- [A lane on an older branch inherits bound rows from the template
  snapshot] → its POI overlays have no document; run the materialize
  command with a current image or rebase (D8).
- [Presence: fading overlays, dead taps] → two frontend edits per family (`PRESENCE_FAMILIES`, selection claims) land before or with PR C (D5).
  - [A′ desyncs cluster clicks] → only the cluster params the frontend forwards may be used; a seed test asserts the tile URL's cluster params are a subset of `FORWARDABLE_CLUSTER_PARAMS`; `cluster_low_zoom_offset` waits for a frontend follow-up.
  - [A schema default edit serves a stale body] → the memo and `style_version` digest the effective values after defaults are applied; tested.
  - [Rollback step 3 destroys customizations] → optional and labelled destructive; export first.
- [Presence density] → always-draw icons from the floor; families and
  floors are an owner decision verified visually on staging; explicit
  `presence_layers` opt-in per basemap.
- [The importance gate is wiped by the frontend type filter] → both hooks are off by default; A′ is enabled by a binding change alone; A is enabled only after the frontend filter-composition PR.
- [User-facing icon size exists on full rows only, and as ten per-overlay
  controls] → the subset twin has no knob (today's accommodations-twin
  precedent); a single cross-overlay control needs the frontend's global
  level (follow-up); a zoom-ladder widget parameter is a possible follow-up
  for the subset profile.
- [Same requirements modified by un-archived changes] → archive after
  `style-profiles-subset` (*Layer registry*) and `tile-asset-versioning`
  (*Caching and API contract*) — both complete, un-archived; their delta
  text is the base of the MODIFIED blocks here, and because this change's
  blocks are supersets the order is load-bearing.
- [Per-request binding cost] → ≈ 0.45 ms per 6 KB document (prototype);
  bound documents are memoized in the shared cache by template digest +
  effective binding values + `BINDING_REVISION`, so only the first render
  after an edit pays; a test pins the memo key inputs.
- [Editor edits a bound row's `style` by mistake] → the field is hidden for
  bound rows; detach first.
- [Validator pin drift] → probes re-run on the backend pin (26.4.4) and the
  frontend's version (26.11.0) agree; closing the drift itself is a
  separate follow-up.

## Migration Plan

1. **PR A — mechanism** (schema, binder, effective-document reads,
   validation, caching, admin, seed ownership incl. bindings and the kind
   rule, no-op skip, two-phase writes). Behaviour-neutral: the seed still
   writes inline styles for the POI rows, now with fingerprints recorded and
   no-op writes skipped. Commit the parity fixtures generated from
   `seed_lib`.
2. **PR B — convert the POI overlays**: `poi-overlay` template pair and
   seed bindings; the converting run binds only rows untouched since the
   last seed (or equal to the fixture); the parity test proves the bound
   documents equal the fixture modulo the icon-size multiplier;
   `poi.icon_scale` is linked on the full rows.
3. **PR C — presence**: `poi-presence` and rows for the families the owner
   picks, wired into the three wodore basemaps; the frontend
   `PRESENCE_FAMILIES` one-liner lands first or together.
4. **Deploy each**: `migrate` → `map_seed`. Verify on staging: `/v1/map/layers`
   entries unchanged except `parameters` on the ten full POI rows (PR B)
   and the new presence links (PR C); the ten style documents equal to the
   pre-deploy snapshot modulo the multiplier; immutable caching on a
   matching `?v=`; a template edit rotates `style_version` and the catalog ETag; a no-op re-deploy rotates nothing; PR A's first run reports how many POI rows differ from the reference fixture; a hand edit of a template and of a binding survives `map_seed`; a detached row survives `map_seed` with its `version` and ignore list; composed basemaps carry the presence
   blocks in serve order and the overlays of those families toggle without
   the fade; `dump_map_styles` output passes both validators.
5. **Rollback**: D8 order — materialize (this image) → previous image →
   previous `map_seed` → later `migrate basemaps 0018`.

## Open Questions

1. **Accommodations** — out now and in a follow-up (recommended), or in
   now? If in: keep its larger icon-size ladder and its z11+ collision
   exemption, and accept retiring `accommodations.icon_scale` for
   `poi.icon_scale`?
2. **User-facing parameter set** — `poi.icon_scale` on the full rows only.
   With the current frontend each of the ten POI overlays shows its **own**
   icon-size control (stored per overlay); one shared definition, ten
   sliders. Accept that, keep per-group parameters instead, or wait for the
   frontend's global-override level? Visibility zooms / label toggles stay
   deferred until the frontend's `minzoom` clamp is parameter-aware —
   agreed?
3. **Server-side binding** (recommended, no frontend change for the
   conversion) — confirmed over client-side `{{layer.*}}` tokens?
4. **Presence scope** — which POI families get a passive basemap presence
   (recommended first set: restaurant, health_and_emergency,
   outdoor_services), and at which icon floors given the density (proposal
   z12 for icons, z15 for names — to be judged visually on staging)? All
   ten? None yet? Two frontend edits per family (the no-fade list and the
   selection claims that make the passive icons clickable) have to land
   first or together — who owns that PR? Is the combined single-source
   block (needs a frontend PR) a wanted follow-up?
5. **Importance gate** — both data-only hooks shipped but disabled
   (recommended): try the tile-parameter variant first
   (`cluster_max_zoom` 9 + `importance_threshold=65`, the parameters the
   frontend forwards on cluster clicks; gated places stay clustered), for
   `health_and_emergency`? `cluster_low_zoom_offset` only after the
   frontend forwards it? The filter variant only after the frontend
   composes authored filters? Confirm the new `min_importance` parameter
   stays deferred.
6. **Seed ownership** — fingerprint rule on templates, inline styles
   **and bindings**; detached rows are never re-attached without
   `--force-styles` and keep their `version`/ignore list; `config`, names
   and legends stay seed-owned; PR A's first run overwrites edits made
   before it (as every deploy does today) and reports POI rows that
   differ from the reference fixture — acknowledged, with an export of
   customized styles before that run? Is rollback step 3 (the previous
   code's `map_seed`, which destroys customizations) wanted at all?
   (recommended: not by default) — agreed?
7. **API surface** — no `style_template` field in `/v1/map/layers`
   (recommended; additively addable later) — agreed?
8. **Slicing and rollout** — three steps (mechanism → conversion → presence; the mechanism as two commits) on this branch — agreed? Does staging/prod run `map_seed` automatically at
   deploy (burginfra), or is it a manual step? Who adds the new presence
   families to the frontend's `PRESENCE_FAMILIES`, and in which PR order?
9. **Name** — the change is filed as `map-style-templates` (the mechanism)
   rather than `shared-poi-layer-styles` (the motivating case); agreed?
10. **Validator pin drift** — backend CI pins `@maplibre/maplibre-gl-style-spec`
    26.4.4 while the frontend is on 26.11.0; AGENTS.md asks to pin with the
    frontend. Follow-up PR by whom?
