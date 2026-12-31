"""Map layer catalog, slots, Martin-parity view and style endpoints.

* ``GET /v1/map/layers`` — THE catalog (dmr controller): the generic
  collection envelope ``{"data": [...], "count": N}`` with exactly one
  **resolved** layer per slug. ``?spec=`` is what the client *wants*
  (the entry's ``spec`` reports what was served — exact → explicit
  chain → single, server-side); no ``variants[]`` arrays, no inline
  style documents. ``?lang=``, ``?role=``, ``?show=`` and sparse
  fieldsets (``fields[map_layers]=…``) narrow the response. Entries are
  rendered per ``lang``: ``name``/``description`` are the row's
  translation for that language (the untranslated name through the
  project-wide fallback chain otherwise), and ``lang`` is part of
  every ETag and body-cache key — a language switch never reuses
  another language's body.
* ``GET /v1/map/layers/{slug}`` — one resolved layer (same shape as
  the collection entries), per-layer ETag.
* ``GET /v1/map/slots`` — the slot registry, generic collection
  envelope.
* ``GET /v1/map/catalog`` — Martin-parity debug view: ``styles`` map
  of slug → ``{name, path}`` with ``?spec=`` resolved into ``path``.
  No selector metadata — not an application data source.
* ``GET /v1/map/styles/{slug}.json`` — the style itself (plain Django
  view, hidden from the OpenAPI schema like other file endpoints):
  resolved by default (a plain MapLibre style for any client),
  ``?mode=tokenized`` keeps parameter tokens for customizing clients,
  ``?spec=`` selects the device-tier variant. ETag + 304.

Layers referencing ``{{env:…}}`` tokens the env registry
(``server.apps.envvars``) cannot resolve are gated out everywhere
(layers, detail, catalog, style endpoint — 404; the detail names the
unresolved variables): a style URL with a literal token would be
unusable upstream, so the layer is simply not part of this
deployment's catalog. Registry edits flip availability at runtime.

All evolving documents share one caching contract built on strong
ETags and no time-based page cache (rendered bodies are cached keyed
by the ETag — version-keyed, self-busting):

* **Catalog documents** (``layers``, ``slots``): ``Cache-Control:
  public, max-age=0, must-revalidate, s-maxage=60, stale-if-error`` —
  browsers revalidate on every use (one online reload is guaranteed
  fresh; offline serves the stored copy), while the CDN edge may
  serve its copy for up to 60 s. The edge hit rate is what removes
  the map-boot round trips; a catalog ≤ 60 s stale is safe.
* **Style documents** are additionally version-keyed: every layer
  entry exposes ``style_version`` (and ``style_url`` already carries
  it as ``?v=``), and a style request whose ``?v=`` matches the
  current token is served ``Cache-Control: public, max-age=31536000,
  immutable`` — the token folds every content input (row ``modified``,
  consumed asset versions, env-registry epoch, the serve-time values
  of volatile parameters — ``Kind.is_volatile``), so the URL changes
  exactly when the content does. This is safe wherever the cache key
  includes the query string — the hub CDN zone provably does. A stale
  or missing ``?v=`` keeps the catalog policy: current, correct
  content, just revalidated; the current token is always visible in the
  ``X-Map-Style-Version`` response header.

Template-bound layers (openspec ``map-style-templates``, design D2/D8/D9)
are served through the same contract: every read of a row's document
is a read of its EFFECTIVE document — inline ``style``, or the bound
template (:meth:`MapLayer.effective_style`, memoized in the shared
cache) — so the style endpoint, the catalog token, the presence
composition, the cache keys and the metadata are identical in shape for
both kinds. Three things follow:

* the token, the render-cache key, the per-style digest, the detail
  ETag and the presence-composition inputs fold the bound template's
  identity (``_binding_inputs``: pk + ``modified`` + document digest,
  digest of the effective binding values, ``binding.BINDING_REVISION``),
  and the catalog version aggregates the template rows — an edit to a
  template reaches every layer bound to it without any row being
  touched;
* the serve-time guard: a bound document that cannot be produced (any
  :class:`binding.BindingError`) — or a produced document that still
  carries a ``{{layer.…}}`` token (the net beneath the binder, which
  rejects token-carrying values) — makes the layer unservable exactly
  like an env-gated one — absent from the layers/detail/catalog views,
  404 on the style endpoint, one warning per layer naming the reason —
  and a presence block that cannot be bound is left out of the
  composition (the basemap still serves);
* binding values never reach a client: ``mode=tokenized`` keeps
  parameter tokens only, and no catalog payload serializes
  ``style_bindings``.
"""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Sequence
from copy import deepcopy
from datetime import datetime
from http import HTTPStatus
from typing import Any

import pydantic
from dmr import Path, Query, modify
from dmr.routing import external_path, path
from pydantic import Field

from django.http import HttpRequest, HttpResponse, HttpResponseRedirect

from server.apps.api.controller import (
    IMMUTABLE_CACHE_CONTROL,
    REVALIDATE_CACHE_CONTROL,
    REVALIDATE_EDGE_CACHE_CONTROL,
    ApiController,
    edge_revalidate_headers,
    etag_page,
    raise_not_found,
    revalidate_headers,
)
from server.apps.api.error_codes import ErrorCode
from server.apps.api.query import dump_sparse, dump_sparse_list, sparse_fields_query
from server.apps.basemaps.seed_lib import (
    STYLE_COMPOSITION_REVISION,
    compose_basemap_style,
    presence_serve_key,
)
from server.apps.translations import LanguageQuery, override

from . import binding, validation
from .models import (
    MapLayer,
    MapLayerAttribution,
    MapLayerCategory,
    MapLayerParameter,
    MapLegend,
    MapLegendItem,
    MapLegendLink,
    MapLegendSection,
    MapParameter,
    MapSlot,
    MapStyleTemplate,
)
from .resolution import (
    missing_env_names,
    resolve_style,
    style_endpoint_url,
    substitute_env,
)

logger = logging.getLogger(__name__)

#: Memo window for the exact catalog version aggregate. The bound is a
#: freshness delay only — an edit becomes visible on reload once the
#: memo expires (next-reload semantics, never a longer window).
CATALOG_VERSION_TTL = 10

#: Cache key of the memoized catalog version (tests clear it after edits).
CATALOG_VERSION_CACHE_KEY = "basemaps:catalog-version"

#: Render epoch of cached style bodies — derived from the env
#: registry's content and memoized: registry values are baked into
#: rendered bodies (``{{env:...}}`` tokens via substitution, including
#: the tile origin's ``{{env:MARTIN_TILE_URL}}``), so every registry
#: change must re-key them. DB-derived on purpose — the default cache is
#: process-local (LocMemCache), so a signal bump would never reach the
#: other gunicorn workers; every worker derives the same value from
#: the DB and converges within the memo window.
STYLE_BODIES_EPOCH_KEY = "basemaps:style-bodies-epoch"

#: Freshness bound of the epoch memo — same bound as the registry row
#: snapshot (``envvars.registry.SNAPSHOT_TTL``).
STYLE_BODIES_EPOCH_TTL = 10

#: Rendered-style body retention. Keys are version-keyed (modified +
#: asset-version digest + registry epoch) so entries fall out of reach
#: on every edit; the TTL merely bounds stranded entries from version
#: churn.
STYLE_CACHE_TTL = 7 * 24 * 3600


# ── Query models ───────────────────────────────────────────────────────


class MapStylesQuery(LanguageQuery):
    """Query params for the Martin-parity catalog view."""

    spec: str | None = Field(
        None,
        description="Device-tier spec (low | medium | high); resolved into path",
        pattern="^(low|medium|high)$",
    )
    profile: str | None = Field(
        None,
        description=(
            "Renderer capability (full | subset); resolved into path. "
            "Omitted: today's profile-agnostic resolution."
        ),
        pattern="^(full|subset)$",
    )


class MapLayerEntry(pydantic.BaseModel):
    """One RESOLVED layer — the served variant, never a variant array.

    Spec-scoped fields (``spec``, ``style_url``, ``parameters``,
    ``attributions``, ``legend``, ``config``, ``interaction``,
    ``anchors``) serialize from the resolved variant row; identity
    fields are slug-scoped. All fields except ``slug`` are optional so
    sparse fieldsets can narrow the entry.
    """

    model_config = pydantic.ConfigDict(extra="ignore")

    # Identity (slug-scoped)
    slug: str
    role: str = ""
    name: str = Field(
        "",
        description=(
            "Layer name in the request language (``lang``): the row's "
            "translation when it carries one, else the untranslated name "
            "through the project-wide fallback chain. Same for every "
            "``spec``/``profile`` variant of the slug."
        ),
    )
    description: str = Field(
        "",
        description=(
            "Layer description (info sheet), localized like ``name`` — the "
            "untranslated text while the row carries no translation."
        ),
    )
    icon_url: str | None = Field(
        None,
        description=(
            "Menu icon: SVG URL of the layer's icon — the mono glyph of an "
            "icon-library override (MapLayer.icon), else of the layer's "
            "category (its primary, else first legend, else first filter "
            "link). null when the layer has neither."
        ),
    )
    icon_color: str | None = Field(
        None,
        description=(
            "Color of the icon's category (null for an icon-library override) "
            "— a tint hint; clients may render the mono glyph black."
        ),
    )
    icon_badge: str = ""
    slot: str | None = Field(
        None,
        description=(
            "Insertion slot of an overlay, bottom to top: background (area "
            "overlays), routes (line overlays, under every label), places "
            "(point/symbol overlays, under the main labels), ways (the "
            "reserve). A client adds the overlay before the basemap's "
            "anchor for this slot (`anchors`). null for basemaps."
        ),
    )
    order: int = 0
    show: bool = True
    is_default: bool = False
    min_zoom: float | None = None
    max_zoom: float | None = None
    coverage_bbox: list[float] | None = None
    fallback_min_zoom: float | None = None
    fallback: str | None = None
    preview_url: str | None = None

    # Served variant (spec-scoped)
    spec: str = ""
    profile: str = "full"
    version: str | None = Field(
        None,
        description=(
            "Rules the served variant's style document was validated "
            "against — the maplibre style-spec release for full profiles "
            "(e.g. '26.4.4') or the subset revision for subset profiles "
            "(e.g. '0.1'). null for externally authored styles. NOT the "
            "cache-busting token — that is ``style_version``."
        ),
    )
    style_url: str = ""
    style_version: str | None = Field(
        None,
        description=(
            "Version token of this layer's style documents. Append it as "
            "``v`` to ANY style URL variant of this layer "
            "(``/v1/map/styles/{slug}.json?spec=…&mode=tokenized&v=<token>``) "
            "to receive an immutable, CDN- and browser-cacheable response. "
            "``style_url`` already carries it for the served variant. "
            "null for externally authored styles (nothing to version)."
        ),
    )
    modified: str = ""

    # Rich metadata (spec-scoped; resolved row)
    config: dict[str, Any] | None = None
    interaction: dict[str, Any] | None = None
    anchors: dict[str, Any] | None = Field(
        None,
        description=(
            "Basemap only: one insertion anchor per slot, each naming the "
            "basemap layer the slot's overlays render below — "
            "{'background': {'before': 'layer-id'}, 'routes': {...}, "
            "'places': {...}, 'ways': {...}}. An anchor naming a layer the "
            "style lacks is dropped by clients (that slot lands on top). "
            "null for overlays and raster basemaps, where overlays stack "
            "on top in slot order."
        ),
    )
    parameters: list[dict[str, Any]] = []
    categories: list[dict[str, Any]] = []
    attributions: list[dict[str, Any]] = []
    license: dict[str, Any] | None = None
    legend: dict[str, Any] | None = None


class MapLayersEnvelope(pydantic.BaseModel):
    """Generic collection envelope (api-conventions)."""

    data: list[dict[str, Any]]
    count: int


MapLayerFields = sparse_fields_query(map_layers=MapLayerEntry)


class LayersQuery(LanguageQuery, MapLayerFields):
    """Query parameters for the layers collection."""

    spec: str | None = Field(
        None,
        description=(
            "Device-tier spec the client WANTS (low | medium | high); "
            "the backend resolves exact → explicit chain → single and "
            "reports the served spec per entry"
        ),
        pattern="^(low|medium|high)$",
    )
    profile: str | None = Field(
        None,
        description=(
            "Renderer capability the client DECLARES (full | subset): "
            "full walks full→subset within each tier (tier respected "
            "before format richness); subset never receives full "
            "variants — slugs without a subset variant drop out. "
            "Omitted: today's profile-agnostic resolution (backward "
            "compatible)."
        ),
        pattern="^(full|subset)$",
    )
    role: str | None = Field(
        None,
        description="Filter by layer role (basemap | overlay)",
        pattern="^(basemap|overlay)$",
    )
    show: bool | None = Field(
        None,
        description=(
            "Opt-in visibility filter (true | false). Default: all "
            "layers — hidden fallback basemaps stay resolvable for "
            "client-side fallback chains"
        ),
    )


class SlotsQuery(LanguageQuery):
    """Query parameters for the slots collection."""


class LayerPath(pydantic.BaseModel):
    """Path params for the layer detail endpoint."""

    slug: str


# ── Catalog version + conditional caching ─────────────────────────────


def _catalog_version_models() -> tuple[type, ...]:
    """Every model the layers/slots/catalog payloads serialize.

    Including the env registry (``envvars.EnvVar``): registry edits
    change resolved ``style_url``s and layer availability, so they must
    rotate the catalog version. Imports live in the function to keep
    the app-import graph lean.
    """
    from server.apps.categories.models import Category
    from server.apps.envvars.models import EnvVar
    from server.apps.licenses.models import License
    from server.apps.organizations.models import Organization
    from server.apps.symbols.models import Symbol

    return (
        MapLayer,
        MapSlot,
        MapParameter,
        MapLegend,
        MapLegendSection,
        MapLegendItem,
        MapLegendLink,
        MapLayerCategory,
        MapLayerParameter,
        MapLayerAttribution,
        # Style templates: a template edit changes every bound layer's
        # document (and token) without touching the layer rows — the
        # catalog ETag must follow it (map-style-templates D8)
        MapStyleTemplate,
        Category,
        EnvVar,
        Organization,
        License,
        # icon_url embeds the icon category's stored glyph — a swapped
        # symbol file must rotate the catalog body
        Symbol,
    )


def catalog_version() -> str:
    """Exact version of everything the catalog payloads serialize.

    ``max(modified)`` catches edits, the row count catches deletes —
    one aggregate per table, memoized for ``CATALOG_VERSION_TTL``
    seconds (a freshness bound, not a staleness window: the memo only
    delays an edit's visibility by at most the TTL). Every versioned
    model here is TimeStamped (``Category`` included since its
    timestamps landed); non-TimeStamped in-place edits are no longer a
    documented limitation.
    """
    from django.core.cache import cache
    from django.db.models import Max

    def compute() -> str:
        parts = []
        for model in _catalog_version_models():
            agg: dict[str, Any] = {"c": model.objects.count()}
            # Every serialized model is TimeStamped now (Category gained
            # created/modified with the tile-asset-versioning change); the
            # field check stays as a guard for future non-versioned
            # additions (count-only there).
            if "modified" in {f.name for f in model._meta.get_fields()}:
                agg["m"] = model.objects.aggregate(m=Max("modified"))["m"]
            stamp = agg["m"].isoformat() if agg.get("m") else "-"
            parts.append(f"{model.__name__}:{agg['c']}:{stamp}")
        # The entries embed per-layer style version tokens whose inputs
        # (registry epoch, asset versions, volatile-kind clocks) are not
        # table aggregates — fold them in, or a cached catalog body (24 h
        # keyed by this ETag, plus 60 s at the edge) would keep handing
        # out stale tokens. A stale token never yields wrong content — the
        # style endpoint verifies it before stamping immutable — but it
        # would silently lose the immutable edge caching.
        from .tile_assets import asset_versions, version_digest

        parts.append(f"epoch:{_style_bodies_epoch()}")
        parts.append(f"assets:{version_digest(asset_versions())}")
        # Code-side content revisions folded into every token: the binder's
        # (template-bound rows) and the presence composition's (basemaps).
        # A bump rotates the tokens without touching a row — without them
        # here a revalidating client or edge would keep the catalog that
        # hands out the old ``?v=`` (immutable at the edge for a year).
        parts.append(f"binding:{binding.BINDING_REVISION}")
        parts.append(f"composition:{STYLE_COMPOSITION_REVISION}")
        # the layers' served names and descriptions — content, not
        # ``modified`` (see ``_layer_text_digest``)
        parts.append(f"text:{_layer_text_digest()}")
        for kind in MapParameter.Kind:
            served = kind.serve_time_value()
            if served is not None:
                parts.append(f"serve_time:{kind}:{served}")
        return hashlib.sha256("|".join(parts).encode()).hexdigest()[:16]

    return str(
        cache.get_or_set(CATALOG_VERSION_CACHE_KEY, compute, CATALOG_VERSION_TTL)
    )


#: Layer-row columns whose text the catalog serves LOCALIZED: ``name``
#: and ``description`` serialize as ``name_i18n or name`` under the
#: request's ``lang`` — the base columns (the German master data,
#: ``LANGUAGE_CODE``) and the ``i18n`` translations together decide what
#: a client reads, so both are version inputs of the documents that
#: embed them. Keyed by the row identity (slug/spec/profile) to keep
#: variant rows apart.
_LAYER_TEXT_FIELDS: tuple[str, ...] = (
    "slug",
    "spec",
    "profile",
    "name",
    "description",
    "i18n",
)


def _text_input(row: Sequence[Any]) -> str:
    """One layer row's localized text as a version input.

    ``row`` carries :data:`_LAYER_TEXT_FIELDS` in order (a
    ``values_list`` tuple or the attributes read off an instance). The
    ``i18n`` mapping is dumped with sorted keys: the stored key order is
    not content.
    """
    return "text:" + json.dumps(list(row), ensure_ascii=False, sort_keys=True)


def _layer_text_digest() -> str:
    """Content digest of every layer row's localized text.

    The catalog ETag folds the names and descriptions it serves as
    CONTENT rather than through ``MapLayer.modified`` alone: the
    timestamp moves on every row write through the ``upd_mod`` trigger,
    but it proved unreliable as a change signal in this stack (see
    :func:`_style_bodies_epoch`) — and a translation edit that did not
    move it would keep a cached catalog body serving the old name under
    the old ETag (24 h keyed by the ETag, plus the edge). The table is
    a few dozen rows, read once per ``CATALOG_VERSION_TTL`` window.
    """
    rows = MapLayer.objects.order_by(*_LAYER_TEXT_FIELDS[:3]).values_list(
        *_LAYER_TEXT_FIELDS
    )
    return hashlib.sha256(
        "\n".join(_text_input(row) for row in rows).encode()
    ).hexdigest()[:16]


def _binding_inputs(layer: MapLayer) -> list[str]:
    """Cache and token inputs of a template-bound row (D8).

    Empty for inline and external rows. A bound document is a pure
    function of three things, and each is folded in as a string:

    * the template row — pk, ``modified`` and a CONTENT digest of its
      document (content-derived, because ``modified`` proved unreliable
      as a change signal in this stack);
    * the row's effective binding values — built-ins ∪ schema defaults ∪
      ``style_bindings``, digested AFTER the defaults so a changed
      default or built-in rotates exactly like a changed binding, and
      only the edited row rotates when a binding changes;
    * ``binding.BINDING_REVISION`` — the binder's semantics are a content
      input (the ``STYLE_COMPOSITION_REVISION`` pattern).

    Consumed by ``style_version``, the style-body cache key and digest,
    and ``_layer_version`` (the detail ETag). Requires the template to
    be loaded (``select_related("style_template")`` — every feeding
    queryset does).
    """
    template = layer.style_template
    if template is None:
        return []
    template_input = (
        f"template:{template.pk}:{template.modified.isoformat()}:"
        f"{binding.template_document_digest(template)}"
    )
    bindings_input = f"bindings:{binding.binding_values_digest(layer)}"
    revision_input = f"binding:{binding.BINDING_REVISION}"
    return [template_input, bindings_input, revision_input]


def _has_owned_document(layer: MapLayer) -> bool:
    """True when the layer serves a document of ours — inline or
    template-bound (``style_version`` has something to version); false
    for external ``style_url`` rows and rows without a style source."""
    return layer.style is not None or layer.style_template is not None


def _produced_document(layer: MapLayer) -> tuple[dict[str, Any] | None, str | None]:
    """The layer's produced document and, when it may not be served, why.

    ``(document, None)`` — the inline ``style``, the bound template, or
    ``None`` for an external row. ``(None, reason)`` when the document
    must not reach a client:

    * a bound document that cannot be produced — any
      :class:`binding.BindingError` (a leftover or malformed token, a
      missing required binding, ``null`` or a non-scalar inline or in a
      key, a key collision, a binding value carrying a token);
    * a produced document that STILL carries a ``{{layer.<key>}}`` token.
      The binder rejects token-carrying values, so this is the residual
      case: a document memoized before it did, or an inline row written
      behind the save gate. The spec is absolute — no binding token is
      ever served — so the guard is a second net beneath the binder.

    The reason is deterministic for a row state (the caller uses it as a
    warning memo key).
    """
    try:
        document = layer.effective_style()
    except binding.BindingError as exc:
        return None, f"its bound document cannot be produced: {exc}"
    if isinstance(document, dict):
        leftover = sorted(validation.unknown_binding_tokens(document))
        if leftover:
            kind = "bound document" if layer.is_bound else "style"
            return None, (
                f"its {kind} still carries binding token(s): "
                + ", ".join(f"{{{{layer.{key}}}}}" for key in leftover)
            )
    return document, None


def _owned_document(layer: MapLayer) -> dict[str, Any] | None:
    """The layer's effective document, or ``None`` when there is none.

    Inline ``style`` as stored, the bound template, ``None`` for
    external rows — and ``None`` for a row whose document may not be
    served (the serve-time guard, :func:`_unservable_reason`, reports
    the reason; callers that only need the document treat the row as
    document-less, as it is unservable anyway).
    """
    return _produced_document(layer)[0]


def _layer_version(slug: str) -> str:
    """Version input for one layer detail response (any variant row).

    The detail body embeds the layer's ``style_version`` token, whose
    inputs (registry epoch, asset versions, volatile clocks) are not
    row attributes — fold them in like ``catalog_version`` does, or
    the 24 h ETag-keyed body cache would keep serving a stale token
    after an asset publish or registry edit (stale token ⇒ missed
    immutable caching, never wrong content: the style endpoint
    verifies the token before stamping immutable).

    Template-bound rows fold ``_binding_inputs`` (a template edit
    reaches the token without any row change) and basemap rows the
    presence-composition inputs — the same list ``style_version``
    consumes — so a presence edit or rewire rotates the basemap's
    detail ETag together with its token. The served ``name`` and
    ``description`` are folded in as content (``_text_input``): the
    body embeds them, and a translation edit must rotate the ETag even
    if ``modified`` were not to move.
    """
    from django.db.models import Max

    from .tile_assets import asset_versions, version_digest

    modified = MapLayer.objects.filter(slug=slug).aggregate(m=Max("modified")).get("m")
    parts = [modified.isoformat() if modified else ""]
    parts.append(_style_bodies_epoch())
    parts.append(version_digest(asset_versions()))
    serve_time: dict[str, str] = {}
    for layer in (
        MapLayer.objects.filter(slug=slug)
        .select_related("style_template")
        .prefetch_related(
            "layer_parameters__parameter",
            "layer_categories__category__symbol_mono",
            "icon__symbol_mono",
            "icon__symbol_color",
        )
    ):
        serve_time.update(layer.serve_time_parameter_values())
        # the entry embeds icon_url/icon_color — a swapped glyph, a new
        # color or a changed link must rotate the token too
        parts.append(
            "|".join(_layer_icon(layer, list(layer.layer_categories.all()))[2])
        )
        parts.append(
            _text_input([getattr(layer, field) for field in _LAYER_TEXT_FIELDS])
        )
        parts.extend(_binding_inputs(layer))
        if layer.role == MapLayer.Role.basemap and _has_owned_document(layer):
            parts.extend(basemap_composition(layer)[1])
    if serve_time:
        parts.append(repr(sorted(serve_time.items())))
    return "|".join(parts)


def _collection_version(_request: HttpRequest, **_: Any) -> str:
    return catalog_version()


def _detail_version(_request: HttpRequest, slug: str = "", **_: Any) -> str:
    return _layer_version(slug)


# ── Resolved-layer serialization ──────────────────────────────────────


def _style_url(
    layer: MapLayer,
    token: str | None = None,
    profile: str | None = None,
    *,
    document: dict[str, Any] | None,
) -> str:
    """Serving URL of the resolved variant's style document.

    ``document`` is the row's produced effective document
    (:func:`_owned_document`) — produced ONCE by the caller and read by
    the version token too: every production is a memo read plus a
    leftover-token walk of the whole document (review SF4).

    Owned styles carry the layer's ``?v=`` version token (immutable,
    self-busting at every cache that keys the query string — the hub
    CDN zone provably does); externally authored styles resolve env
    tokens server-side and stay unversioned (their target is not ours
    to version). ``profile`` echoes the client's capability parameter
    — appended only when the request carried one (#331 byte-compat;
    style-profiles-subset D3).
    """
    if not _has_owned_document(layer):
        # Externally authored: resolve env tokens server-side (API keys
        # live in backend config and never reach the client as params).
        return substitute_env(layer.style_url or "")
    if document is None:
        # A bound row that cannot be served (serve-time guard): nothing
        # of ours to point at — the catalog never serializes it.
        return ""
    url = style_endpoint_url(layer.slug, layer.spec, profile=profile)
    if token is None:
        _blocks, block_inputs = basemap_composition(layer)
        token = style_version(
            layer, extra_inputs=block_inputs, blocks=_blocks, document=document
        )
    if token:
        separator = "&" if "?" in url else "?"
        url = f"{url}{separator}v={token}"
    return url


def style_version(
    layer: MapLayer,
    *,
    versions: dict[str, Any] | None = None,
    epoch: str | None = None,
    now: datetime | None = None,
    extra_inputs: list[str] | None = None,
    blocks: list[dict[str, Any]] | None = None,
    document: dict[str, Any] | None = None,
) -> str | None:
    """URL version token for one layer's style documents (``?v=``).

    ``None`` for externally authored styles — nothing of ours to
    version — and for a bound row whose document cannot be produced
    (unservable; see ``_servable``). The token is the identity of the
    style CONTENT behind the URL: it folds every input the rendered
    bodies depend on (the row's ``modified``, the asset-version groups
    the style consumes, the env-registry epoch) and, for layers with
    volatile parameters (``Kind.is_volatile`` — e.g. the runtime
    ``date``), the serve-time value: the resolved body bakes it in, so
    its immutable URL must rotate on the value's clock (this
    over-rotates the tokenized twin, which is harmless: a fresh URL,
    never a stale body). Mode-agnostic on purpose: tokenized and
    resolved variants share the token — they are distinct URLs
    (``mode`` query) with distinct cache entries, re-keyed by the same
    inputs.

    Template-bound rows additionally fold ``_binding_inputs`` (template
    identity + document digest, effective binding values digest,
    binder revision): a template edit rotates every bound layer's token
    while its row is untouched, a binding edit rotates only that layer.

    ``blocks`` are the presence blocks composed into this basemap's
    body (``basemap_composition``): their asset URLs — tile versions
    included — are baked into the same served document, so the asset
    versions they consume are inputs of the token too.

    Must be computed from the same memoized ``versions``/``epoch`` as
    the body render in a request (see ``get_map_style``) so an
    immutable stamp can never pair a token with a body it does not
    describe. ``now`` pins the volatile clocks for tests.

    ``document`` is the row's own produced document (before any basemap
    composition) when the caller already has it — the style endpoint
    passes the one it serves instead of producing it again.
    """
    if document is None:
        if not _has_owned_document(layer):
            return None
        document = _owned_document(layer)
        if document is None:
            return None

    from .tile_assets import asset_versions, consumed_versions, version_digest

    if versions is None:
        versions = asset_versions()
    if epoch is None:
        epoch = _style_bodies_epoch()
    consumed = consumed_versions(document, versions)
    # The composed body bakes the presence blocks' tile URLs — their
    # ``&v=<asset version>`` included — into the same document, so the
    # blocks' consumed asset versions are inputs of that body too. Folded
    # as a list: a block's sprite/font slot must not mask the basemap's
    # own. (Before: a tile-source revision rotated the body cache but not
    # the token, and the immutable URL kept serving the old body.)
    if blocks:
        consumed = {
            **consumed,
            "blocks": [consumed_versions(block, versions) for block in blocks],
        }
    serve_time = layer.serve_time_parameter_values(now)
    if serve_time:
        consumed = {**consumed, **serve_time}
    source = "|".join(
        (
            str(layer.pk),
            layer.spec,
            layer.modified.isoformat(),
            version_digest(consumed),
            epoch,
            # basemap composition inputs: the overlay rows whose blocks
            # the endpoint merged in — a block change rotates every
            # basemap URL that carries it (owner 2026-11-17)
            *(extra_inputs or []),
            # template identity, binding values, binder revision —
            # a template edit rotates every bound layer, a binding edit
            # only its own row (map-style-templates D8)
            *_binding_inputs(layer),
        )
    )
    return hashlib.sha256(source.encode()).hexdigest()[:12]


def _resolved_entry(layer: MapLayer, profile: str | None = None) -> dict[str, Any]:
    """One resolved layer as a wire-shaped dict (i18n active).

    ``profile`` is the client's capability parameter echo (``None`` =
    the request carried none → ``style_url`` stays byte-identical to
    the pre-profile URL); the entry always reports the resolved row's
    own ``profile``/``version``.
    """
    # The effective document is produced ONCE per entry: the version
    # token and the style URL read the same copy (each production is a
    # memo read plus a leftover-token walk of the whole document).
    document = _owned_document(layer)
    _blocks, block_inputs = basemap_composition(layer)
    token = style_version(
        layer, extra_inputs=block_inputs, blocks=_blocks, document=document
    )
    coverage_bbox = None
    if layer.coverage and layer.coverage.bbox:
        coverage_bbox = list(layer.coverage.bbox)

    parameters = [
        {
            "slug": link.parameter.slug,
            "kind": link.parameter.kind,
            "label": link.parameter.label_i18n,  # noqa: WPS308
            "description": link.parameter.description_i18n,  # noqa: WPS308
            "default": link.default_override
            if link.default_override is not None
            else link.parameter.default,
            "constraints": link.parameter.constraints,
        }
        for link in layer.layer_parameters.all()
    ]

    category_links = list(layer.layer_categories.all())
    categories = [
        _category_projection(link.category, link.use, link.order)
        for link in category_links
        if link.category.is_active
    ]
    icon_url, icon_color, _icon_inputs = _layer_icon(layer, category_links)

    attributions = [
        {
            "name": link.organization.name_i18n or link.organization.name,
            "attribution": link.organization.attribution_i18n
            or link.organization.attribution,
            "url": link.organization.url,
        }
        for link in layer.layer_attributions.all()
    ]

    license_payload = None
    if layer.license:
        license_payload = {
            "name": layer.license.name_i18n or layer.license.name,  # noqa: WPS308
            "url": layer.license.url,
        }

    return {
        "slug": layer.slug,
        "role": layer.role,
        "name": layer.name_i18n or layer.name,  # noqa: WPS308
        "description": layer.description_i18n or layer.description or "",  # noqa: WPS308
        "icon_url": icon_url,
        "icon_color": icon_color,
        "icon_badge": layer.icon_badge or "",
        "slot": layer.slot.slug if layer.slot else None,
        "order": layer.order,
        "show": layer.show,
        "is_default": layer.is_default,
        "min_zoom": layer.min_zoom,
        "max_zoom": layer.max_zoom,
        "coverage_bbox": coverage_bbox,
        "fallback_min_zoom": layer.fallback_min_zoom,
        "fallback": layer.fallback.slug if layer.fallback else None,
        "preview_url": layer.preview_url or None,
        "spec": layer.spec,
        "profile": layer.profile,
        # The effective rules version: the row's own for inline
        # documents, the TEMPLATE's for bound ones — identical values
        # before and after a conversion (map-style-templates D8)
        "version": layer.rules_version or None,
        "style_url": _style_url(layer, token, profile, document=document),
        "style_version": token,
        "modified": layer.modified.isoformat(),
        "config": _catalog_config(layer),
        "interaction": layer.interaction,
        "anchors": layer.anchors,
        "parameters": parameters,
        "categories": categories,
        "attributions": attributions,
        "license": license_payload,
        "legend": _legend_payload(layer),
    }


def _catalog_config(layer: MapLayer) -> dict[str, Any] | None:
    """Serve-time config for the catalog: the basemap BLOCK is stripped.

    The block carries raw ``{{env:…}}`` tile URLs (server-side
    secrets plumbing) and is a serve-time composition detail — the
    catalog consumer needs ``id_prefix`` only, and the frontend
    contract documents it (Opus review: no block in the API).
    """
    if not layer.config:
        return None
    config = dict(layer.config)
    config.pop("basemap", None)
    return config or None


def _legend_payload(layer: MapLayer) -> dict[str, Any] | None:
    """Serialize the resolved row's legend (frontend-compatible shape).

    Category-driven sections embed the minimal category projection;
    static items carry colors/widths verbatim — ``{{param}}`` tokens
    pass through so clients resolve them with the same defaults ∪
    user-overrides walk they use for styles (variable-aware legends).
    """
    legend = layer.legend
    if legend is None:
        return None
    sections: list[dict[str, Any]] = []
    for section in legend.sections.all():
        entry: dict[str, Any] = {
            "title": section.title_i18n or section.title,  # noqa: WPS308
            "description": section.description_i18n  # noqa: WPS308
            or section.description,
            "type": section.type,
        }
        if section.category_id and section.category is not None:  # type: ignore  # dynamic attr: plugin-less inference gap
            entry["category"] = _category_projection(
                section.category, "legend", section.order
            )
        else:
            entry["items"] = [
                {
                    "label": item.label_i18n or item.label,  # noqa: WPS308
                    "description": item.description_i18n  # noqa: WPS308
                    or item.description,
                    "color": item.color,
                    "width": item.width,
                    "icon": item.icon,
                }
                for item in section.items.all()
            ]
        sections.append(entry)
    links = [
        {
            "name": join.link.label_i18n or join.link.label,  # noqa: WPS308
            "url": join.link.url,
        }
        for join in legend.legend_links.all()
    ]
    payload: dict[str, Any] = {"sections": sections}
    if links:
        payload["links"] = links
    return payload


#: The order in which a layer's category links decide its icon (owner
#: decision 2026-12-07): an explicit ``primary`` link, else the first
#: ``legend`` link, else the first ``filter`` link.
_ICON_USE_ORDER = ("primary", "legend", "filter")


def _layer_icon(
    layer: MapLayer, category_links: list[Any]
) -> tuple[str | None, str | None, list[str]]:
    """The layer's menu icon: ``(icon_url, icon_color, version_inputs)``.

    An icon-library override (``MapLayer.icon`` — its mono symbol, color
    symbol as fallback) wins over every category. Otherwise the icon is
    the mono glyph of the layer's category picked by ``_ICON_USE_ORDER``
    (inactive categories and ones without a mono glyph are skipped) and
    ``icon_color`` is that category's color. ``version_inputs`` names
    everything the two fields depend on, for the ETags.
    """
    inputs: list[str] = []
    override = layer.icon
    if override is not None:
        symbol = override.symbol_mono or override.symbol_color
        if symbol is not None and symbol.svg_file:
            inputs.append(f"icon:{override.pk}:{symbol.svg_file.name}")
            return symbol.svg_file.url, None, inputs
    for use in _ICON_USE_ORDER:
        for link in sorted(category_links, key=lambda link: link.order):
            category = link.category
            if link.use != use or not category.is_active:
                continue
            symbol = category.symbol_mono
            if symbol is None or not symbol.svg_file:
                continue
            inputs.append(f"icon:{category.pk}:{category.color}:{symbol.svg_file.name}")
            return symbol.svg_file.url, category.color or None, inputs
    return None, None, inputs


def _category_projection(category: Any, use: str, order: int) -> dict[str, Any]:
    """Minimal stable category projection (spec D6 — no full DTO).

    Children included so level-aware legends/filters render without a
    second request. Symbol/color fields come straight from the row;
    media URL modes stay a categories-endpoint concern.
    """
    projection: dict[str, Any] = {
        "slug": category.slug,
        "identifier": category.identifier,
        "name": category.name_i18n or category.name,  # noqa: WPS308
        "color": category.color,
        "use": use,
        "order": order,
        "children": [],
    }
    # Iterate the (prefetched) children and filter in Python — calling
    # .filter() on a prefetched relation would issue a fresh query.
    for child in category.children.all():
        if not child.is_active:
            continue
        projection["children"].append(
            {
                "slug": child.slug,
                "identifier": child.identifier,
                "name": child.name_i18n or child.name,  # noqa: WPS308
                "color": child.color,
            }
        )
    return projection


#: (slug, reason) pairs already warned about in this process — the
#: serve-time guard logs each unservable layer once per reason; registry
#: edits and template/layer edits that change the reason re-warn, and a
#: registry edit resets the memo entirely (see ``_registry_changed``).
_gated_warned: set[tuple[str, str]] = set()


def _unservable_reason(
    layer: MapLayer,
    produced: tuple[dict[str, Any] | None, str | None] | None = None,
) -> str | None:
    """Why this deployment cannot serve the layer, or ``None`` when it can.

    Three gates with one treatment (the layer is treated as not present):

    * the document cannot be produced — any
      :class:`binding.BindingError` on a template-bound row (a leftover
      or malformed token, a missing required binding, ``null`` or a
      non-scalar inline or in a key, a key collision, a binding value
      carrying a token: authoring errors that escaped the save and seed
      gates; map-style-templates D9). Checked first so a broken binding
      is reported as such, not as the env problem its unbound inputs
      might mimic;
    * the produced document still carries a ``{{layer.…}}`` token — the
      net beneath the binder (it rejects token-carrying values; a
      document memoized before it did is the residual case). No binding
      token is ever served;
    * ``{{env:…}}`` tokens the env registry cannot resolve — the style
      URL (or document) would carry the literal token, unusable
      upstream. Availability follows the registry and flips at runtime
      when an operator edits it.

    The result is deterministic for a row state, so the caller can use
    it as a warning memo key.

    ``produced`` is the caller's :func:`_produced_document` result for
    this row, when it already has one (the style endpoint serves that
    document — one production per request). The env scan reads the
    produced document itself; only a row without one of ours (external
    ``style_url``) is scanned by ``missing_env()``.
    """
    document, reason = produced if produced is not None else _produced_document(layer)
    if reason is not None:
        return reason
    missing = (
        missing_env_names(document) if document is not None else layer.missing_env()
    )
    if missing:
        return "unresolved environment variable(s): " + ", ".join(sorted(missing))
    return None


def _warn_gated(layer: MapLayer, reason: str) -> None:
    """Log an unservable layer once per (layer, reason) — the guard's
    one-warning contract (a changed reason re-warns; a registry edit
    resets the memo)."""
    key = (layer.slug, reason)
    if key in _gated_warned:
        return
    _gated_warned.add(key)
    logger.warning("Map layer %r not servable — %s", layer.slug, reason)


def _servable(layers: list[MapLayer]) -> list[MapLayer]:
    """Drop layers this deployment cannot serve, warning once each.

    A layer with an ``_unservable_reason`` (unresolved ``{{env:…}}``
    token, or a bound document that cannot be produced) is hidden from
    every catalog view and answers 404 on the style endpoint; one
    warning per layer names the reason (``_gated_warned``).
    """
    servable: list[MapLayer] = []
    for layer in layers:
        reason = _unservable_reason(layer)
        if reason is None:
            servable.append(layer)
            continue
        _warn_gated(layer, reason)
    return servable


def _registry_changed(*_: object, **_kwargs: object) -> None:
    """Env registry edit: availability, catalog and style bodies change.

    Signal receiver wired in ``BasemapsConfig.ready()`` (post_save /
    post_delete on ``envvars.EnvVar``); the registry row snapshot is
    invalidated by ``envvars.registry`` itself. Signals are in-process
    only — the style-body epoch is DB-derived (see
    ``_style_bodies_epoch``), so the other workers re-key within the
    memo window on their own; deleting the epoch memo here just makes
    the editing worker immediate.
    """
    from django.core.cache import cache

    global _gated_warned
    _gated_warned = set()
    cache.delete(CATALOG_VERSION_CACHE_KEY)
    cache.delete(STYLE_BODIES_EPOCH_KEY)


def _prefetched_layers(**filters: Any) -> list[MapLayer]:
    """Active, servable layers with everything ``_resolved_entry`` serializes.

    One query for the rows + select_related FKs, one per prefetch path —
    ``_resolved_entry``/``_legend_payload``/``_category_projection``
    read lazily otherwise (N+1 per layer/section/category). The style
    template is selected: bound rows read it for every document,
    token and binding digest.
    """
    from django.db.models import Prefetch

    from server.apps.categories.models import Category

    layers = list(
        MapLayer.objects.filter(is_active=True, **filters)
        .select_related(
            "slot",
            "coverage",
            "license",
            "fallback",
            "icon__symbol_mono",
            "icon__symbol_color",
            "style_template",
        )
        .prefetch_related(
            "layer_parameters__parameter",
            "layer_categories__category",
            "layer_categories__category__symbol_mono",
            "layer_attributions__organization",
            "legend__sections__items",
            "legend__sections__category",
            "legend__legend_links__link",
            Prefetch(
                "layer_categories__category__children",
                queryset=Category.objects.filter(is_active=True),
            ),
            Prefetch(
                "legend__sections__category__children",
                queryset=Category.objects.filter(is_active=True),
            ),
        )
        .order_by("role", "order", "slug", "spec", "profile")
    )
    return _servable(layers)


def _resolved_layers(
    layers: list[MapLayer], spec: str | None, profile: str | None = None
) -> list[dict[str, Any]]:
    """One resolved entry per slug (server-side spec × profile resolution)."""
    by_slug: dict[str, list[MapLayer]] = {}
    for layer in layers:
        by_slug.setdefault(layer.slug, []).append(layer)
    resolved = [
        picked
        for picked in (
            MapLayer.pick_variant(group, spec, profile) for group in by_slug.values()
        )
        if picked is not None
    ]
    resolved.sort(key=lambda layer: (layer.role, layer.order, layer.slug))
    return [_resolved_entry(layer, profile) for layer in resolved]


# ── Controllers ────────────────────────────────────────────────────────


class MapLayersController(ApiController):
    """The map layer catalog — one resolved layer per slug."""

    @modify(
        operation_id="map-layers",
        headers=edge_revalidate_headers(),
    )
    def get(
        self,
        parsed_query: Query[LayersQuery],
    ) -> MapLayersEnvelope:
        """List resolved map layers (generic collection envelope).

        The backend resolves the wanted ``spec`` per layer (exact →
        explicit chain → single) and reports the served tier — clients
        never select among variants. ``profile`` declares the client's
        renderer capability (subset clients never receive full
        variants). Sparse fieldsets narrow entries.
        """
        filters: dict[str, Any] = {}
        if parsed_query.role:
            filters["role"] = parsed_query.role
        else:
            # Presence rows are composition internals, never
            # client-selectable: an unfiltered listing would otherwise
            # hand them to the overlay picker as ordinary overlays
            # (seen live: the frontend swapped an overlay's style for
            # its presence row on toggle).
            filters["role__in"] = [MapLayer.Role.basemap, MapLayer.Role.overlay]
        if parsed_query.show is not None:
            filters["show"] = parsed_query.show
        with override(parsed_query.lang):
            entries = _resolved_layers(
                _prefetched_layers(**filters), parsed_query.spec, parsed_query.profile
            )
        data = dump_sparse_list(
            MapLayerEntry, entries, parsed_query, "map_layers", "__all__"
        )
        return MapLayersEnvelope(data=data, count=len(data))  # type: ignore[arg-type]


class MapLayerDetailController(ApiController):
    """One resolved layer by slug."""

    @modify(
        operation_id="map-layer-detail",
        headers=revalidate_headers(),
    )
    def get(
        self,
        parsed_path: Path[LayerPath],
        parsed_query: Query[LayersQuery],
    ) -> dict[str, Any]:
        """Get one resolved layer (same shape as the collection entries).

        Per-layer ETag folds the layer's ``modified``, the served
        ``spec`` and ``lang`` — unchanged layers answer 304.
        """
        layer = MapLayer.pick_variant(
            _prefetched_layers(slug=parsed_path.slug),
            parsed_query.spec,
            parsed_query.profile,
        )
        # Presence rows leave through the STYLE endpoint only (basemap
        # composition); the detail endpoint is the public catalog door.
        if layer is None or layer.role == MapLayer.Role.presence:
            raise_not_found(f"No active map layer with slug {parsed_path.slug!r}.")
        with override(parsed_query.lang):
            entry = _resolved_entry(layer, parsed_query.profile)
        return dump_sparse(MapLayerEntry, entry, parsed_query, "map_layers", "__all__")  # type: ignore[no-any-return]


class MapSlotsController(ApiController):
    """The slot registry."""

    @modify(
        operation_id="map-slots",
        headers=edge_revalidate_headers(),
    )
    def get(
        self,
        parsed_query: Query[SlotsQuery],
    ) -> dict[str, Any]:
        """List map slots (generic collection envelope)."""
        with override(parsed_query.lang):
            data = [
                {
                    "slug": slot.slug,
                    "label": slot.label_i18n or slot.label,  # noqa: WPS308
                    "order": slot.order,
                }
                for slot in MapSlot.objects.order_by("order", "slug")
            ]
        return {"data": data, "count": len(data)}


class MapCatalogController(ApiController):
    """Martin-compatible catalog — parity debug view, not app data."""

    @modify(
        operation_id="map-catalog",
        headers=revalidate_headers(),
    )
    def get(
        self,
        parsed_query: Query[MapStylesQuery],
    ) -> dict[str, Any]:
        """Martin-parity catalog: slug → {name, path} only."""
        styles: dict[str, Any] = {}
        with override(parsed_query.lang):
            for entry in _resolved_layers(
                _prefetched_layers(), parsed_query.spec, parsed_query.profile
            ):
                styles[entry["slug"]] = {
                    "name": entry["name"],
                    "path": entry["style_url"],
                }
        return {"styles": styles}


# ── Style endpoint (plain view, hidden from the OpenAPI schema) ───────


def basemap_composition(
    layer: MapLayer,
    exclude_pk: int | None = None,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Presence-layer styles for one basemap row + their version inputs.

    Shared by the style endpoint, the catalog token and the cache key
    (Opus review B1/B2): ONE collector so all three agree on what a
    composed basemap contains.

    Presence layers (``role=presence``, slug
    ``<family>-presence``, ONE full-profile row per family — no
    profile twins: the block carries SDF halo paints, ``promoteId`` and
    ``symbol-sort-key``, none of which the subset whitelist admits) are
    the overlay families' PASSIVE basemap presence: zoomed-in only,
    mono icons in category colors, name labels from high zoom, placed
    directly below the keeper-label band. The style document doubles
    as the compose block (sources/sprite/layers root keys —
    ``compose_basemap_style`` reads exactly those; a presence block
    never carries a slot, see below).

    * subset-profile basemap rows are NOT composed (same rationale as
      before: the Leaflet fallback cannot tint SDF mono glyphs);
    * returns ``(blocks, inputs)`` — the inputs fold into the immutable
      version token AND the style-body cache digest, so a presence
      edit (or a change to the composition code itself,
      ``STYLE_COMPOSITION_REVISION``) rotates URLs and bodies together;
    * ``exclude_pk`` leaves one presence row out — the admin live
      editor editing that row contributes the row's own document.

    Bound presence rows (map-style-templates) are read through their
    EFFECTIVE document: a block that cannot be bound (any
    ``BindingError``) is skipped with a warning and the basemap still
    serves — never a document with a ``{{layer.…}}`` token in it — and
    its inputs fold the template's digest, so a template edit rotates
    every basemap composing a bound row. An INLINE presence row that
    cannot be served (a leftover binding token written behind the save
    gate, an unresolved env token) is skipped the same way and warns the
    same once (review round 3, nit 2).
    """
    if (
        layer.role != MapLayer.Role.basemap
        or layer.profile == MapLayer.Profile.subset
        or not _has_owned_document(layer)
    ):
        return [], []
    # Per-basemap selection is the presence_layers M2M (owner
    # 2026-11-24): EXPLICIT opt-in — the seed wires the wodore vector
    # basemap family; raster/external basemaps stay clean. An empty
    # set composes nothing. The template and the binding columns are
    # loaded with the row: a bound block binds here.
    presences = list(
        layer.presence_layers.filter(is_active=True)
        .select_related("style_template")
        .only(
            "pk",
            "slug",
            "modified",
            "style",
            "style_template",
            "style_bindings",
            "min_zoom",
            "max_zoom",
        )
        .order_by("slug")
    )
    if exclude_pk is not None:
        presences = [row for row in presences if row.pk != exclude_pk]
    # Serve order = the explicit cross-family collision priority
    # (seed_lib.PRESENCE_SERVE_ORDER): MapLibre places the block composed
    # highest first, and the first-placed symbol wins a collision.
    presences.sort(key=lambda row: presence_serve_key(row.slug))
    blocks: list[dict[str, Any]] = []
    inputs: list[str] = []
    linked: list[str] = []
    for presence in presences:
        style = _owned_document(presence)
        if style is None:
            # The serve-time guard for presence blocks: a block that
            # cannot be served — bound and unbindable, or carrying a
            # ``{{layer.…}}`` token / an unresolved env token from
            # whatever source — is skipped (never served with a token in
            # it), named once like the catalog's gated layers; the
            # basemap still serves.
            reason = _unservable_reason(presence)
            if reason is not None:
                _warn_gated(presence, reason)
            continue
        if not (isinstance(style, dict) and style.get("layers")):
            continue
        # NO slot reaches the composer: a presence block always takes
        # the keeper-band placement (compose_basemap_style's anchorless
        # path). A slot anchor would drop it below every label again —
        # the stacking fixed on 2026-11-27. (The seed once declared
        # ``"slot": "routes"`` for the transport presence — inert only
        # while no such slot row existed; ``routes`` is a seeded slot
        # since the places/routes split, so the rule now matters.) A
        # legacy root ``slot`` pasted into the stored document is
        # stripped here — the style spec does not reject unknown root
        # keys.
        blocks.append({key: value for key, value in style.items() if key != "slot"})
        linked.append(presence.slug)
        inputs.append(f"presence:{presence.pk}:{presence.modified.isoformat()}")
        # A bound block is also a function of its template and binding
        # values — the same inputs the presence row's own token folds.
        inputs.extend(_binding_inputs(presence))
    # The LINK set itself is a content input: linking/unlinking a
    # presence changes the composed body without touching any row's
    # ``modified`` — without this the style-body cache and the version
    # token would keep serving the pre-rewire composition (seen live:
    # the dev server served a presence-less basemap after the seed
    # wired the M2M). Keyed by the row's slug: a style document's
    # ``name`` is optional in the style spec, and an admin edit that
    # drops it must not 500 every basemap and catalog request.
    inputs.append("presence-links:" + ",".join(linked))
    # The composition CODE is a version input too: a change to
    # compose_basemap_style or to the keeper band changes every
    # composed body without touching any row. Without this the token
    # would not rotate, and an immutable URL would serve the previous
    # stacking for up to a year.
    inputs.append(f"composition:{STYLE_COMPOSITION_REVISION}")
    return blocks, inputs


def get_map_style(request: HttpRequest, slug: str) -> HttpResponse:
    """Serve a layer style — resolved by default, tokenized opt-in.

    ``?spec=`` picks the device-tier variant (exact → explicit chain →
    single — the response reports the served spec); ``?profile=``
    narrows by renderer capability (full walks full→subset per tier,
    subset never receives full variants — omitted stays
    profile-agnostic, like ``spec``); ``?v=`` with the
    layer's current ``style_version`` token (from ``/v1/map/layers`` or
    this endpoint's ``X-Map-Style-Version`` header) serves the response
    as immutable — the token changes exactly when the content does.
    A stale or missing token still serves the current content, under
    the bounded-staleness catalog policy.
    """
    profile = request.GET.get("profile")
    if profile not in (None, MapLayer.Profile.full, MapLayer.Profile.subset):
        profile = None  # unknown values degrade to profile-agnostic (like spec)
    layer = MapLayer.pick_variant(
        MapLayer.objects.filter(slug=slug).select_related("style_template"),
        request.GET.get("spec"),
        profile,
    )
    if layer is None:
        return _style_error(
            f"No active map layer with slug {slug!r}.", HTTPStatus.NOT_FOUND
        )

    # Serve-time guard: an env-gated layer (unresolved ``{{env:…}}``
    # token in the registry) or a bound row whose document cannot be
    # produced (any binder error) is never served broken — report the
    # layer as absent, like the catalog, naming the reason. The document
    # is produced ONCE per request: the guard, the body and the version
    # token below all read this one (a bound row's memo read, an inline
    # row's leftover-token scan — each a walk over the whole document).
    produced = _produced_document(layer)
    reason = _unservable_reason(layer, produced)
    if reason is not None:
        _warn_gated(layer, reason)
        return _style_error(
            f"Layer {slug!r} is not available in this deployment: {reason}.",
            HTTPStatus.NOT_FOUND,
        )

    tokenized = request.GET.get("mode") == "tokenized"

    if not _has_owned_document(layer):
        # Externally authored style: redirect with env resolved.
        resolved_url = substitute_env(layer.style_url or "")
        if not resolved_url:
            return _style_error(
                f"Layer {slug!r} has neither style nor style_url.",
                HTTPStatus.NOT_FOUND,
            )
        response = HttpResponseRedirect(resolved_url)
        response.headers["Cache-Control"] = REVALIDATE_CACHE_CONTROL
        return response

    # Basemap composition (owner 2026-11-17): the POI families' passive
    # presence rows (role=presence — "my POIs, not the basemap's") merge
    # in at SERVE time, so admin edits to either row survive. The
    # composed document is what gets resolved, cached, digested and
    # ETagged; the contributing rows' inputs and the composition
    # revision fold into the immutable version token (either change
    # rotates every basemap URL that carries it).
    #
    # Subset-profile basemap rows (Leaflet fallback) are NOT composed:
    # the block carries SDF halo paints and operators the subset
    # whitelist forbids, and the fallback renderer cannot tint anyway.
    #
    # The EFFECTIVE document (inline, or the template bound to this
    # row's values) feeds everything below — a bound row and an
    # equivalent inline row are indistinguishable from here on.
    # The composer mutates its argument — never the row's stored
    # document (a bound document is already a copy; the inline one is
    # the instance's own dict).
    own_doc = produced[0]
    style_doc = own_doc
    if style_doc is None:  # pragma: no cover — the guard above caught it
        return _style_error(
            f"Layer {slug!r} has no servable style document.", HTTPStatus.NOT_FOUND
        )
    blocks, block_inputs = basemap_composition(layer)
    if blocks:
        style_doc = compose_basemap_style(
            deepcopy(style_doc), blocks, anchors=layer.anchors
        )

    from .tile_assets import (
        asset_versions,
        consumed_versions,
        inject_asset_versions,
        version_digest,
    )

    versions = asset_versions()
    # Per-style digest: only the version groups this style's asset URLs
    # consume — a hut-data edit re-keys the huts overlay, not the
    # basemaps. Placeholder-aware, so it runs on the authored style
    # before resolution (absolutization preserves paths) — the COMPOSED
    # document for basemaps (the injected sprite URLs consume their
    # own version groups).
    consumed = consumed_versions(style_doc, versions)
    if block_inputs:
        # Fold the composition inputs into the digest TOO — the digest
        # feeds the style-body cache key, so an overlay-block edit must
        # not keep serving the pre-edit composed body under the old key
        # (Opus review B2: the token rotated but the cache did not).
        consumed = {
            **consumed,
            **{f"basemap-block:{i}": value for i, value in enumerate(block_inputs)},
        }
    binding_inputs = _binding_inputs(layer)
    if binding_inputs:
        # … and likewise the template inputs of a bound row: a template
        # edit re-keys the rendered body of every bound layer, a binding
        # edit that of its own row — both while the row's ``modified``
        # stays put (map-style-templates D8).
        consumed = {
            **consumed,
            **{f"binding:{i}": value for i, value in enumerate(binding_inputs)},
        }
    if not tokenized:
        # Resolved mode bakes serve-time values into volatile
        # parameters — the cache key and ETag must rotate with them, or
        # a cached body would serve yesterday's value until any other
        # key input changes (bounded now by STYLE_CACHE_TTL, but a day
        # of stale values is still wrong).
        serve_time = layer.serve_time_parameter_values()
        if serve_time:
            consumed = {**consumed, **serve_time}
    digest = version_digest(consumed)

    # One epoch per request: a registry edit landing between the cache
    # lookup and the store must not file a pre-edit body under the
    # post-edit epoch (it would survive the full STYLE_CACHE_TTL).
    epoch = _style_bodies_epoch()
    # Version-keyed immutability: a ``?v=`` matching the current token
    # makes the URL self-busting (token folds every content input), so
    # every cache may treat the response as permanently fresh. Computed
    # from the same request-pinned ``versions``/``epoch`` as the body
    # below — an immutable stamp can never pair a token with a body it
    # does not describe. Stale/missing token: current content under the
    # bounded-staleness catalog policy (s-maxage=60), never immutable.
    token = style_version(
        layer,
        versions=versions,
        epoch=epoch,
        extra_inputs=block_inputs,
        blocks=blocks,
        # the row's own document, as produced above (the composed body is
        # a copy; the blocks are folded separately)
        document=own_doc,
    )
    versioned = token is not None and request.GET.get("v") == token
    cache_control = (
        IMMUTABLE_CACHE_CONTROL if versioned else REVALIDATE_EDGE_CACHE_CONTROL
    )
    cached = _style_cache_get(layer, tokenized, digest, epoch=epoch)
    if cached is not None:
        body, etag = cached
        if request.headers.get("If-None-Match") == etag:
            response = HttpResponse(status=HTTPStatus.NOT_MODIFIED)
        else:
            response = HttpResponse(body, content_type="application/json")
        response.headers["ETag"] = etag
        response.headers["Cache-Control"] = cache_control
        response.headers["X-Map-Spec"] = layer.spec
        if token:
            response.headers["X-Map-Style-Version"] = token
        return response

    api_url = request.build_absolute_uri("/").rstrip("/")
    values = layer.authored_parameter_values()
    # Volatile parameters get a serve-time value so the resolved style
    # stays fetchable (spec: 'Runtime-scope parameters … resolved mode
    # substitutes the declared default').
    for link in layer.layer_parameters.select_related("parameter"):
        if values.get(link.parameter.slug) is None:
            served = link.parameter.serve_time_value()
            if served is not None:
                values[link.parameter.slug] = served

    payload = resolve_style(
        style_doc,
        values,
        tokenized=tokenized,
        api_url=api_url,
    )
    # Serve-time asset versioning: ``?v=`` on Martin sprite/glyph/tile
    # URLs (and registry-listed external URLs) — the version digest is
    # folded into the cache key and the body content into the ETag, so
    # a published version change re-renders and busts on the next
    # conditional request.
    payload = inject_asset_versions(payload, versions)
    if not tokenized:
        payload = _inject_serving_metadata(payload, layer)

    body = json.dumps(payload, separators=(",", ":"))
    etag_source = "|".join(
        (
            slug,
            layer.spec,
            "tokenized" if tokenized else "resolved",
            str(layer.modified),
            digest,
            hashlib.sha256(body.encode()).hexdigest(),
        )
    )
    etag = f'"{hashlib.sha256(etag_source.encode()).hexdigest()}"'

    if request.headers.get("If-None-Match") == etag:
        response = HttpResponse(status=HTTPStatus.NOT_MODIFIED)
    else:
        response = HttpResponse(body, content_type="application/json")
        _style_cache_set(layer, tokenized, body, etag, digest, epoch=epoch)
    response.headers["ETag"] = etag
    response.headers["Cache-Control"] = cache_control
    response.headers["X-Map-Spec"] = layer.spec
    if token:
        response.headers["X-Map-Style-Version"] = token
    return response


def _inject_serving_metadata(
    payload: dict[str, Any], layer: MapLayer
) -> dict[str, Any]:
    """Attach served-spec reporting + version (client cache sync).

    ``wd:version`` is the row's ``modified`` — for a template-bound row
    the LATER of the row's and the template's: the document changes
    with either (map-style-templates D2).
    """
    metadata = payload.setdefault("metadata", {})
    if isinstance(metadata, dict):
        modified = layer.modified
        template = layer.style_template
        if template is not None and template.modified > modified:
            modified = template.modified
        metadata["wd:served_spec"] = layer.spec
        metadata["wd:slug"] = layer.slug
        metadata["wd:version"] = modified.isoformat()
    return payload


def _style_bodies_epoch() -> str:
    """Current render epoch of style bodies, derived from the registry.

    Digest over every row's ``(name, value, is_active, env_fallback)``
    plus the row count, memoized — any conceivable registry edit changes
    it, every worker derives the identical value from the DB, and no
    cross-process signal is needed. Content-derived on purpose:
    ``modified`` timestamps proved unreliable as a change signal in
    this stack (observed regressing to the creation instant on
    ``update_or_create``), while a value edit is exactly what must
    re-key the bodies. Empty table → digest of the empty tuple.
    """
    from django.core.cache import cache

    epoch: str | None = cache.get(STYLE_BODIES_EPOCH_KEY)
    if epoch is None:
        from server.apps.envvars.models import EnvVar

        rows = list(
            EnvVar.objects.values_list(
                "name", "value", "is_active", "env_fallback"
            ).order_by("name")
        )
        digest = hashlib.sha256(repr(rows).encode()).hexdigest()[:16]
        epoch = f"{digest}:{len(rows)}"
        cache.set(STYLE_BODIES_EPOCH_KEY, epoch, STYLE_BODIES_EPOCH_TTL)
    return epoch


def _style_cache_key(
    layer: MapLayer, tokenized: bool, digest: str = "", epoch: str | None = None
) -> str:
    """Render cache key — version-bumped by ``modified``, the
    asset-version digest (a published sprite/font/tile version change
    re-renders even when the layer row is untouched) and the registry
    epoch (registry values are baked into bodies at render time).

    A template-bound row additionally carries its ``_binding_inputs``
    (template identity + document digest, binding values digest, binder
    revision) between ``modified`` and the digest — the digest folds
    them too; both together keep the key unreachable after a template
    or binding edit even if a caller computed the digest without them.

    ``epoch`` pins the epoch for one request (read once, reused for
    the cache get *and* set) — a registry edit landing mid-request
    must not file a pre-edit body under the post-edit epoch.
    """
    resolved = _style_bodies_epoch() if epoch is None else epoch
    binding_inputs = _binding_inputs(layer)
    # Inline/external rows keep the pre-template key shape (no deploy-
    # wide cold miss of the cached bodies); a bound row carries its
    # template inputs between ``modified`` and the digest.
    binding_stamp = f"{'|'.join(binding_inputs)}:" if binding_inputs else ""
    return (
        f"basemaps:style:{layer.pk}:{layer.spec}:"
        f"{'tokenized' if tokenized else 'resolved'}:"
        f"{layer.modified.isoformat()}:{binding_stamp}{digest}:{resolved}"
    )


def _style_cache_get(
    layer: MapLayer, tokenized: bool, digest: str = "", *, epoch: str | None = None
) -> tuple[str, str] | None:
    from django.core.cache import cache

    return cache.get(_style_cache_key(layer, tokenized, digest, epoch))


def _style_cache_set(
    layer: MapLayer,
    tokenized: bool,
    body: str,
    etag: str,
    digest: str = "",
    *,
    epoch: str | None = None,
) -> None:
    from django.core.cache import cache

    # No unbounded retention: the key embeds ``modified`` + the per-style
    # asset-version digest + the registry epoch — any style/parameter/
    # asset-version/registry edit changes the key — and a generous TTL
    # bounds stranded entries from version churn.
    cache.set(
        _style_cache_key(layer, tokenized, digest, epoch),
        (body, etag),
        timeout=STYLE_CACHE_TTL,
    )


def _style_error(detail: str, status: HTTPStatus) -> HttpResponse:
    """Error body in the project-wide API shape."""
    from django.http import JsonResponse

    return JsonResponse(
        {"code": ErrorCode.not_found, "detail": detail},
        status=status,
    )


paths: list[Any] = [
    path(
        "layers",
        etag_page(_collection_version, REVALIDATE_EDGE_CACHE_CONTROL)(
            MapLayersController.as_view()
        ),
        name="map-layers",
    ),
    path(
        "layers/<str:slug>",
        etag_page(_detail_version)(MapLayerDetailController.as_view()),
        name="map-layer-detail",
    ),
    path(
        "slots",
        etag_page(_collection_version, REVALIDATE_EDGE_CACHE_CONTROL)(
            MapSlotsController.as_view()
        ),
        name="map-slots",
    ),
    path(
        "catalog",
        etag_page(_collection_version)(MapCatalogController.as_view()),
        name="map-catalog",
    ),
    external_path(
        "styles/<slug>.json",
        get_map_style,
        openapi=None,
        name="map-style",
    ),
]
