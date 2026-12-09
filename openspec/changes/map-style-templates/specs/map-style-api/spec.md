# map-style-api Delta

## MODIFIED Requirements

### Requirement: Style endpoint — resolved mode (default)

The system SHALL serve `GET /v1/map/styles/{slug}.json` returning a complete, plain MapLibre style with `version: 8`: parameter tokens substituted with defaults, environment secrets (API keys held in backend configuration) substituted server-side, and all sprite, glyph, and tile URLs absolutized to their serving origins. The response SHALL contain no unresolved `"{{...}}"` tokens and no root-relative URLs. For a layer bound to a style template (map-style-templates) the document SHALL be produced by binding the template to the row's values **server-side** before this pipeline runs; the URL, the document shape and the layer, source and sprite ids SHALL be those of an equivalent inline document, and no `{{layer.…}}` binding token SHALL appear in either resolved or tokenized mode.

#### Scenario: Any-client consumption

- **WHEN** a client without any Wodore-specific machinery fetches the resolved style
- **THEN** it is a valid MapLibre style: version 8, absolute sprite/glyph URLs, defaults baked in

#### Scenario: Env substitution is server-side

- **WHEN** a `style_url` or style references an environment secret (e.g. a MapTiler key)
- **THEN** the served document contains the resolved value in both resolved and tokenized modes, and the secret is never exposed as an overridable parameter

#### Scenario: Template-bound layer is served complete

- **WHEN** a client fetches the resolved style of a POI overlay bound to the shared `poi-overlay` template
- **THEN** it receives a complete style whose source id, layer ids, sprite id and tile URL carry that group's bindings, indistinguishable in shape from an inline-authored document

#### Scenario: Binding tokens never leave the server

- **WHEN** a template-bound layer is served with `?mode=tokenized`
- **THEN** the document still carries its parameter tokens (`{{poi.icon_scale}}`) and no `{{layer.` substring anywhere

### Requirement: Caching and API contract

The layers, layer-detail, slots, style and catalog responses SHALL carry a
strong ETag and `Cache-Control: public, max-age=0, must-revalidate,
stale-if-error=604800`. The layers/slots ETag SHALL fold an exact catalog
version (max `modified` + counts over every model the payload serializes,
memoized at most 10 seconds), `lang`, `spec`, `role`, `show`, the sparse
fieldset selection and the resolved API version; rendered bodies SHALL be
cached keyed by that version (time-based page caching is removed). The
style ETag SHALL hash the response body content (not its length); the
rendered-style cache key SHALL likewise embed both the layer `modified`
timestamp and the asset-version digest (the digest is load-bearing in
the cache key; the body hash alone already covers the ETag). Served
style documents SHALL append a `?v=<version>` query parameter to
tile-server sprite URLs, the glyphs URL template, and tile URL
templates of registered versioned Martin sources. URLs that already
carry a query string or `{{double-brace}}` parameter tokens SHALL NOT
be modified; single-brace MapLibre runtime tokens (`{z}`, `{fontstack}`,
`{range}`) are part of the template and SHALL be preserved. URLs with no
published version SHALL be served unversioned.

For template-bound layers (map-style-templates) the `?v=` style-version
token, the rendered-style cache key and per-style digest, the layer-detail
ETag and the presence-composition inputs SHALL additionally fold the bound
template's identity and `modified`, content digests of the template
document and of the row's `style_bindings`, and the binding revision; the
catalog version SHALL aggregate the template rows. No new API version is
created: the layers, layer-detail and style payloads keep their shape and
URLs.

#### Scenario: One-reload freshness

- **WHEN** a layer's `show` flag changes and an online client reloads
- **THEN** the conditional request answers non-304 with current data — no
  time window applies anywhere in the chain

#### Scenario: Version-keyed body cache

- **WHEN** any serialized model row changes
- **THEN** the catalog version changes, the previous body cache entries are
  unreachable by key, and the new body renders once

#### Scenario: Asset version change re-renders and re-keys

- **WHEN** a published asset version changes while the layer row is untouched
- **THEN** the style ETag changes, the conditional request answers non-304
  with re-rendered asset URLs, and the previous rendered body is unreachable
  by cache key

#### Scenario: Equal-length body change still busts

- **WHEN** the body changes from one version string to another of identical
  length
- **THEN** the ETag differs (content hash, not length) and clients receive
  the new body

#### Scenario: Self-rotating URLs are never double-versioned

- **WHEN** a tile URL template already contains a query string (e.g. the
  availability source's `?date={{date}}&days=4`)
- **THEN** the injector leaves it exactly as authored

#### Scenario: Template edit rotates token and body

- **WHEN** a curator edits a template's document while every bound layer row
  is untouched
- **THEN** each bound layer's `style_version` changes, the previous rendered
  bodies are unreachable by cache key, the catalog ETag changes, and a
  request with the previous `?v=` is answered with the new body under the
  bounded-staleness policy (not immutable)

#### Scenario: Binding edit rotates only that layer

- **WHEN** a bound layer's `style_bindings` change
- **THEN** that layer's `style_version`, style body and detail ETag change
  while the other layers bound to the same template keep their tokens and
  bodies

#### Scenario: Catalog version follows templates

- **WHEN** a template row is created, edited or deleted
- **THEN** the layers / slots collection ETag changes within the catalog
  version memo window (at most 10 seconds)
