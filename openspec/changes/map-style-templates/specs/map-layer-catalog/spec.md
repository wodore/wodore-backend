# map-layer-catalog Delta

## MODIFIED Requirements

### Requirement: Layer registry

The system SHALL maintain map layers (`MapLayer`) with a stable `slug`, a device tier `spec` (`low` | `medium` | `high`), a rendering `profile` (`full` | `subset`, default `full`), a rules `version` string, a `role` (`basemap` | `overlay` | `presence` — a passive basemap layer composed into basemaps at serve time), i18n name and description (modeltrans), an icon-library reference with an optional badge reference, a slot reference, display order, visibility flags (`is_active`, `show`, `is_default` for basemaps), zoom bounds, and — exactly one of — an inline MapLibre `StyleSpecification` (`style` JSONB), an externally authored `style_url`, or a style template (`style_template`) together with per-row `style_bindings` (see map-style-templates). Overlay rows MAY carry a `config` JSONB (filter/legend/settings layout) and interaction hints; basemap rows MAY carry anchors, a preview image, and a `fallback` reference to another basemap layer. The `profile` SHALL name the format richness of the variant's style document — `full` for complete MapLibre styles, `subset` for documents restricted to the subset whitelist (valid full MapLibre styles by construction, renderable by simpler engines) — never a renderer. The `version` SHALL record the rules the document was validated against: the `@maplibre/maplibre-gl-style-spec` release for `full` rows (e.g. `26.4.4`), the subset revision for `subset` rows (e.g. `0.1`); it SHALL be required for inline `style` rows, MAY be empty for externally authored `style_url` rows, and SHALL be empty on template-bound rows — the bound document's rules version is the template's. A template-bound row's `profile` SHALL equal its template's `profile`, and `style_bindings` SHALL be permitted only on template-bound rows. The style document's internal `"version": 8` field SHALL remain unchanged for both profiles.

#### Scenario: Style source exclusivity

- **WHEN** a layer is saved with more than one style source — `style` and `style_url`, `style` and `style_template`, or `style_url` and `style_template` — or with none
- **THEN** the save is rejected with a validation error naming the conflicting (or missing) sources

#### Scenario: Slug stability across variants

- **WHEN** the same logical layer exists at two device tiers (e.g. `ch-swisstopo-light` at `high` and `low`)
- **THEN** both rows share the slug and differ only in `spec`, and layer identity for groups and preferences remains the slug

#### Scenario: Version records the validation rules

- **WHEN** a `subset` row validated against subset v0.1 and a `full` row validated against style-spec `26.4.4` are served
- **THEN** each carries its own rules `version` (`0.1` / `26.4.4`) while both style documents still declare `"version": 8` internally

#### Scenario: Profile and spec are independent dimensions

- **WHEN** the same slug exists as `(medium, full)` and `(medium, subset)`
- **THEN** both rows are valid variants of one layer, and variant resolution — not the slug — decides which one a given client receives

#### Scenario: Version required for inline styles

- **WHEN** an inline `style` row is saved without a `version`, or an externally authored `style_url` row is saved with one
- **THEN** the first is rejected with a validation error; the second is accepted (external documents are not ours to version)

#### Scenario: Template-bound row carries no inline document

- **WHEN** a layer row is saved with a `style_template` and no inline `style`
- **THEN** the row is accepted with an empty `version`, and the layers / layer-detail endpoints report the template's rules `version` as the row's `version`

#### Scenario: Profile must match the template

- **WHEN** a `subset` layer row is saved bound to a `full` template
- **THEN** the save is rejected naming the profile mismatch

#### Scenario: Bindings without a template rejected

- **WHEN** a layer row is saved with `style_bindings` but no `style_template`
- **THEN** the save is rejected with a validation error

### Requirement: Parameter registry

The system SHALL maintain map parameters (`MapParameter`) with a unique slug, a `kind`, i18n label and description, a default value, and optional constraints. Kinds SHALL include scalars (`number`, `color`, `boolean`, `enum`, `string`, `date`) and widget kinds whose default is a MapLibre expression subtree (`opacity-curve` first). Layers SHALL reference parameters M2M through a join carrying an optional per-layer default override. Styles SHALL reference parameters as standalone JSON token nodes (`"{{slug}}"`). The `layer.` prefix SHALL be reserved for style-template binding tokens (map-style-templates): parameter slugs SHALL NOT start with `layer.`, and every layer bound to a template SHALL link each parameter the template references.

#### Scenario: Unknown token rejected

- **WHEN** a style is saved containing a `"{{token}}"` node whose slug is not linked to the layer (or the global registry)
- **THEN** the save is rejected naming the unknown token

#### Scenario: Opacity widget validation

- **WHEN** an `opacity-curve` default or override is saved whose zoom stops are not strictly ascending or whose opacity values fall outside 0–1
- **THEN** the save is rejected

#### Scenario: Shared parameter, per-layer override

- **WHEN** two layers link the same parameter and one sets a per-layer default override
- **THEN** the other layer's served default is unchanged

#### Scenario: Date parameter typing

- **WHEN** a parameter of kind `date` (ISO 8601) is linked to a layer whose style embeds its token in a source URL (e.g. the availability GeoJSON endpoint)
- **THEN** clients refetch that source when the value changes, and resolved-mode serving substitutes the parameter's declared default date

#### Scenario: Override resolution order

- **WHEN** a parameter value is resolved for serving or client application
- **THEN** the most specific value wins: registry default, then authored per-layer override, then user global override, then user per-layer override

#### Scenario: Reserved parameter prefix rejected

- **WHEN** a parameter is saved with a slug starting with `layer.` (e.g. `layer.slug`)
- **THEN** the save is rejected naming the reserved prefix

#### Scenario: Template parameter linked by every bound layer

- **WHEN** a layer bound to a template that references `{{poi.icon_scale}}` is saved without a link to that parameter
- **THEN** the save is rejected naming the unlinked parameter

### Requirement: Seed and parity

The system SHALL provide an idempotent `map_seed` command provisioning slots, parameters, organization/license links, style templates and the bindings of template-bound layers, the current overlays and basemaps (styles as fixture files), and default overlay groups. Style templates SHALL be written before the layer rows that bind them. Style content the seed writes — template documents, inline styles and the bindings of bound rows — SHALL be owned by content fingerprint: content customized since the previous seed run SHALL NOT be overwritten and the row SHALL be reported, and the seed SHALL never change a row's style-source kind on its own (a detached inline row stays inline; see map-style-templates); all other seeded fields keep being rewritten. A parity check SHALL verify that the seeded, resolved style output for previously Martin-served styles equals the Martin-served file modulo URL absolutization.

#### Scenario: Seed is idempotent

- **WHEN** `map_seed` runs twice without model changes
- **THEN** the second run reports no changes

#### Scenario: Parity with Martin-served styles

- **WHEN** the resolved style for `wd-outdoor-base-mtk` is compared with `tile_server/styles/wd-outdoor-base-mtk.json`
- **THEN** they are identical except absolutized sprite/glyph/tile URLs

#### Scenario: Customized style survives the seed

- **WHEN** a curator edits a seeded style document (a template's document, a seeded row's inline `style` or its `style_bindings`) in the admin and `map_seed` runs again
- **THEN** the stored content still equals the curator's edit and the run reports the row as customized

#### Scenario: Detached row stays inline

- **WHEN** a curator detaches a bound layer row (inline `style`, no template) and `map_seed` runs again with a bound seed definition
- **THEN** the row keeps its inline `style`, is not re-bound, and the run reports it as detached

#### Scenario: Templates are seeded before the layers that bind them

- **WHEN** `map_seed` runs on an empty database
- **THEN** every layer row it writes with a `style_template` references a template row that already exists with the same profile
