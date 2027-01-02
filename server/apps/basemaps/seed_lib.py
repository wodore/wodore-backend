"""Seed helpers — Python ports of the frontend overlay factories.

Mirrors ``wodore-frontend-quasar`` ``src/stores/map/utils/{raster,
overlays,overlay-huts,overlay-transport}.ts`` so ``map_seed``
provisions the current frontend definitions as database rows. Helper
functions (not fixture files) keep the small overlay styles readable
and diffable; the two big authored basemap styles (mtk/ofm) load from
fixture JSON files (``fixtures/styles/``).
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from copy import deepcopy
from dataclasses import dataclass, replace
from itertools import pairwise
from typing import Any
from urllib.parse import parse_qsl

from server.apps.envvars.registry import resolve_setting
from server.apps.geometries.config.density import CAP_M as ISOLATION_CAP_M
from server.apps.geometries.config.density import FAMILY_FLOORS as POI_KIND_FLOORS
from server.apps.geometries.config.density import ISOLATION_FIELD as POI_ISOLATION_FIELD
from server.apps.geometries.config.density import (
    ISOLATION_FLOOR_MAX as POI_ISOLATION_FLOOR_MAX,
)
from server.apps.geometries.config.density import (
    ISOLATION_FLOOR_MIN as POI_ISOLATION_FLOOR_MIN,
)
from server.apps.geometries.config.density import (
    ISOLATION_FLOOR_PARAM as POI_ISOLATION_FLOOR_PARAM,
)

# Canonical Martin glyph route, extension-less ON PURPOSE: Martin 301s
# `/font/{stack}/{range}.pbf` to this route while DROPPING the query
# string (martin <= 1.16.1 `redirect_font_ext`), so a `.pbf` template
# would strip the serve-time `?v=` asset version off every glyph
# request — an extra redirect round-trip per fontstack/range and a
# cache key that never rotates on font changes. The canonical route
# answers 200 directly with the query intact.
GLYPHS = "{{env:MARTIN_TILE_URL}}/font/{fontstack}/{range}"

SWISSTOPO_HOSTS = tuple(f"wmts{i}.geo.admin.ch" for i in range(10))


def swisstopo_wmts_urls(
    layer: str, matrix_set: int = 3857, fmt: str = "png"
) -> list[str]:
    """The ten swisstopo WMTS REST host templates (frontend parity)."""
    return [
        f"https://{host}/1.0.0/{layer}/default/current/"
        f"{matrix_set}/{{z}}/{{x}}/{{y}}.{fmt}"
        for host in SWISSTOPO_HOSTS
    ]


def waymarkedtrails_urls(kind: str) -> list[str]:
    """Waymarked Trails XYZ tiles."""
    return [f"https://tile.waymarkedtrails.org/{kind}/{{z}}/{{x}}/{{y}}.png"]


def opacity_levels(
    zoom_out: float = 0.0,
    zoom_main: float = 0.8,
    zoom_in: float = 0.3,
) -> list[Any]:
    """Port of the frontend ``opacityLevels()`` interpolate expression.

    Stops aligned with the overlay zoom floor: overlays fade in from
    z8 and adapt to street zooms by z16.
    """
    return [
        "interpolate",
        ["linear"],
        ["zoom"],
        8,
        zoom_out,
        9,
        zoom_main * 0.8,
        13,
        zoom_main,
        16,
        zoom_in,
    ]


def raster_style(
    name: str,
    tiles: list[str],
    *,
    layer_ids: list[str] | None = None,
    min_zoom: int = 0,
    max_zoom: int = 22,
    tile_size: int = 256,
    attribution: str = "",
    opacity_token: str | None = None,
) -> dict[str, Any]:
    """Port of ``getRasterStyle()`` — one raster source + layer(s)."""
    layer_ids = layer_ids or [name]
    layers: list[dict[str, Any]] = []
    sources: dict[str, Any] = {}
    for layer_id in layer_ids:
        paint: dict[str, Any] = {}
        if opacity_token:
            paint["raster-opacity"] = f"{{{{{opacity_token}}}}}"
        layers.append(
            {
                "id": f"wd-{layer_id}",
                "type": "raster",
                "source": f"wd-{layer_id}",
                "minzoom": min_zoom,
                "maxzoom": max_zoom,
                **({"paint": paint} if paint else {}),
            }
        )
        sources[f"wd-{layer_id}"] = {
            "type": "raster",
            "tiles": tiles,
            "tileSize": tile_size,
            **({"attribution": attribution} if attribution else {}),
        }
    return {
        "version": 8,
        "name": name,
        "sources": sources,
        "glyphs": GLYPHS,
        "layers": layers,
    }


def swisstopo_overlay_style(
    name: str,
    layer: str | list[str],
    *,
    opacity_token: str | None = None,
    min_zoom: int = 0,
) -> dict[str, Any]:
    """Port of ``getSwisstopoOverlay()`` → inline style.

    Each WMTS layer gets its own raster source (frontend parity: one
    source per swisstopo layer, ids prefixed ``wd-``).
    """
    layer_ids = [layer] if isinstance(layer, str) else layer
    layers: list[dict[str, Any]] = []
    sources: dict[str, Any] = {}
    for layer_id in layer_ids:
        source_id = f"wd-{layer_id}"
        paint: dict[str, Any] = {}
        if opacity_token:
            paint["raster-opacity"] = f"{{{{{opacity_token}}}}}"
        layers.append(
            {
                "id": source_id,
                "type": "raster",
                "source": source_id,
                "minzoom": min_zoom,
                **({"paint": paint} if paint else {}),
            }
        )
        sources[source_id] = {
            "type": "raster",
            "tiles": swisstopo_wmts_urls(layer_id),
            "tileSize": 256,
        }
    return {
        "version": 8,
        "name": name,
        "sources": sources,
        "glyphs": GLYPHS,
        "layers": layers,
    }


# ── Huts + availability overlay (vector + vector, frontend parity) ──
#
# Mirrors the CURRENT frontend ``hutsStyle`` (overlay-huts.ts): one style,
# both sources. Availability rides the Martin ``availability`` function
# source (backend #341): one MVT feature per hut with the per-day series
# flattened into scalar props — expressions read them with literal day
# keys (``d{day}_status`` …), the feature-level ``days`` prop replaces the
# old ``["length", ["get", "data"]]`` guard. Sprites match what Martin
# serves from the database category sync (``color/``, ``mono/``,
# ``primitive/`` variants — there is no ``simple/``/``detailed/``
# variant) plus the SDF sprite for runtime-tinted mono glyphs.


def _avail_colors(day: int) -> list[Any]:
    return [
        "match",
        ["get", f"d{day}_status"],
        "empty",
        "#25BF5E",
        "low",
        "#F6AD4B",
        "medium",
        "#EA9A37",
        "free_unknown",
        "#7FAB88",
        "high",
        "#C3731F",
        "full",
        "#961A17",
        "rgba(0,0,0,0)",
    ]


def _occupation_day_layer(day: int) -> dict[str, Any]:
    """One day column of the availability strip (frontend parity)."""

    def occ_translate(day: int) -> list[Any]:
        return [
            "interpolate",
            ["linear"],
            ["zoom"],
            9,
            [
                "literal",
                [(day - 1.5) * 7, 11 + abs(day - 1.5) * -2],
            ],
            20,
            [
                "literal",
                [(day - 1.5) * 40, 90 + abs(day - 1.5) * -10],
            ],
        ]

    return {
        "id": f"wd-huts-occupation-day{day}",
        "type": "symbol",
        "source": "wd-bookings",
        "source-layer": "availability",
        "minzoom": 6,
        "layout": {
            "visibility": "visible",
            "text-field": [
                "case",
                ["<", day, ["get", "days"]],
                [
                    "case",
                    # Unknown day: a single "?" — the source reports
                    # free=0/total=0 with no real counts, so "0\n0"
                    # would be misleading.
                    ["==", ["get", f"d{day}_status"], "unknown"],
                    "?",
                    [
                        "concat",
                        # the free/total props are absent if the source
                        # does not publish the count (free_unknown)
                        [
                            "case",
                            ["==", ["get", f"d{day}_free"], None],
                            "?",
                            ["to-string", ["get", f"d{day}_free"]],
                        ],
                        "\n",
                        [
                            "case",
                            ["==", ["get", f"d{day}_total"], None],
                            "?",
                            ["to-string", ["get", f"d{day}_total"]],
                        ],
                    ],
                ],
                "",
            ],
            "text-size": ["interpolate", ["linear"], ["zoom"], 12, 7, 14, 10],
            # Match the wd-outdoor-base-mtk basemap typography (place-label
            # voice + non-latin fallback, same Martin glyph endpoint).
            "text-font": ["Barlow Semi Condensed SemiBold", "Noto Sans Bold"],
            "icon-allow-overlap": True,
            "icon-ignore-placement": True,  # never evict basemap labels
            "text-allow-overlap": True,
            "icon-image": [
                "coalesce",
                [
                    "image",
                    [
                        "concat",
                        "wd:color/amenity.availability.",
                        [
                            "case",
                            ["<", day, ["get", "days"]],
                            ["get", f"d{day}_status"],
                            "unknown",
                        ],
                    ],
                ],
                ["image", "wd:color/amenity.availability.unknown"],
            ],
            "icon-size": [
                "interpolate",
                ["linear"],
                ["zoom"],
                7,
                0.1,
                12,
                0.3,
                15,
                0.6,
            ],
        },
        "paint": {
            "icon-translate": occ_translate(day),
            "text-translate": occ_translate(day),
            # The wd-outdoor-base-mtk style's standard pale halo — keeps
            # the numbers readable where dots overlap terrain labels.
            "text-halo-color": "rgba(242, 247, 244, 0.9)",
            "text-halo-width": 0.8,
            "text-opacity": [
                "interpolate",
                ["linear"],
                ["zoom"],
                9,
                0,
                10,
                0.4,
                12,
                0.6,
            ],
            "icon-opacity": [
                "interpolate",
                ["linear"],
                ["zoom"],
                6,
                0,
                8,
                0.8,
                9,
                1,
                11,
                1,
                13,
                0.7,
            ],
        },
    }


# ── Selection plates and their icon twins ─────────────────────────────
#
# MapLibre has no per-feature z-index and draws in style order, so a
# SELECTED place is raised to the top of the style as two layers: its
# selection plate (a ``*-selected`` white disc with a ring, opacity-gated
# on ``feature-state selected``) and an "icon twin" of the icon layer —
# the icon's declutter-proof redraw (``icon-allow-overlap`` +
# ``icon-ignore-placement``) whose filter matches nothing until the
# frontend sets it to the selected place's id, so exactly one icon is
# drawn on top of the raised plate. A plate without a twin cannot be
# raised (the disc would cover the icon), so every plate the seed defines
# has one, built by :func:`_selected_icon_twin` and listed in the
# document's ``wd:selected_twins`` manifest (:data:`SELECTED_TWINS_METADATA_KEY`)
# — the table the frontend reads instead of guessing twins by suffix.

#: The halo color at rest — the fixed halo of every icon twin, and what
#: a HOVERED or SELECTED feature too (owner 2026-12-24: hover must not
#: recolour the halo — it shows the plate + a neutral ring instead,
#: :func:`_hover_plate`).
_HALO_DEFAULT_COLOR = "#ffffff"

#: Root ``metadata`` key listing a document's selection twins — one
#: ``{"plate", "twin", "icons", "id"}`` entry per twin layer, in
#: document order (:func:`selected_twins_manifest`). Present only in
#: documents that carry twins; a composed basemap carries its presence
#: blocks' entries after its own (``compose_basemap_style``).
SELECTED_TWINS_METADATA_KEY = "wd:selected_twins"

#: Suffix of a twin's id: the plate's id + ``-icon``.
SELECTED_ICON_SUFFIX = "-icon"

#: The feature property a twin's filter matches nothing on — the stable
#: id the source ``promoteId``s, i.e. the feature-state key the plate
#: reads and the frontend writes. ``slug``: the hut tiles and every
#: geoplaces source (raw places carry their slug; it is never empty).
SLUG_ID_PROPERTY = "slug"
#: Transitland stops (the transport overlay and its presence): the
#: tiles carry no slug; ``onestop_id`` is the stable key the sources
#: promote — and no stop has an empty one.
ONESTOP_ID_PROPERTY = "onestop_id"

#: Editor-comment key through which a twin records the icon layer it
#: mirrors, the id property it filters on and the filter a prepared twin
#: admits — ``//``-prefixed, so it is copied, never scanned, and stripped
#: on every serve/dump/validate path (like ``//#id``);
#: :func:`selected_twins_manifest` derives the manifest from it, so the
#: manifest can never drift from the layers.
TWIN_ANNOTATION_KEY = "//wd:selected-twin"


def matches_nothing(id_property: str) -> list[Any]:
    """The filter of an icon twin at rest: no RAW feature carries an
    empty id (a hut's slug and a Transitland ``onestop_id`` never are),
    so the twin lays out nothing until the frontend replaces the filter
    with the selected place's id on click (and restores this one on
    deselect — the frontend's ``twinHiddenFilter``). Known gap, kept for
    parity with the frontend: the geoplaces tiles' anonymous server-side
    CLUSTER features carry ``slug: ''`` below a family's raw floor, so
    this filter lets them through — :func:`_selected_icon_twin` paints a
    twin with an empty id transparent, so they never show."""
    return ["==", ["get", id_property], ""]


def _has_zoom(node: Any) -> bool:
    """Whether ``["zoom"]`` appears anywhere in ``node``."""
    if isinstance(node, list):
        return node == ["zoom"] or any(_has_zoom(child) for child in node)
    return False


def _ungate(node: Any) -> Any:
    if not isinstance(node, list) or not _has_zoom(node):
        return deepcopy(node)
    op = node[0]
    if op in ("all", "any"):
        clauses = [_ungate(child) for child in node[1:]]
        if op == "any":
            if any(clause is True for clause in clauses):
                return True
            clauses = [clause for clause in clauses if clause is not False]
        else:
            clauses = [clause for clause in clauses if clause is not True]
        if not clauses:
            return True
        if len(clauses) == 1:
            return clauses[0]
        return [op, *clauses]
    # any other clause in which zoom appears — a comparison on a zoom
    # step (the importance gate), a bare zoom floor, a case on zoom, a
    # negation of one of those: TRUE where the layer draws everything
    return True


def ungated_filter(filt: Any) -> Any:
    """``filt`` with every zoom-dependent clause removed — what a selection
    PLATE and a prepared icon TWIN admit: a selected place shows its ring
    and its icon at any zoom (a place picked from the chooser below its
    band's floor or importance gate), so only the band's own split stays
    — the raw-place count, the kinds, the transit modes. What remains
    admits every place the layer can ever draw, and never a place of
    another band.

    ``filt`` is read as a filter over ``all`` / ``any``; every clause in
    which ``["zoom"]`` appears anywhere is zoom-dependent and is dropped
    as TRUE — true where the layer draws everything: the importance gate
    ``importance >= step(zoom, …)``, a mode floor ``zoom >= n``, a ``case``
    on zoom, the negation of any of them. ``all`` loses its TRUE clauses
    (and is TRUE when none is left); ``any`` with a TRUE clause is TRUE;
    a single remaining clause is unwrapped. A filter without zoom comes
    back as an equal copy; ``None`` (a layer without a filter) is
    everything.
    """
    if filt is None:
        return True
    return _ungate(filt)


def _selected_icon_twin(
    *,
    plate: Mapping[str, Any],
    icon_layer: Mapping[str, Any],
    id_property: str = SLUG_ID_PROPERTY,
    icon_size: list[Any] | None = None,
    twin_filter: Any = None,
) -> dict[str, Any]:
    """``<plate id>-icon``: the redraw of ``icon_layer`` on its selection
    plate — the twin the frontend raises with the plate.

    Everything comes from the two layers it joins. The icon layer's
    ``source`` / ``source-layer`` and icon layout: the SAME ``icon-image``
    and ``icon-size`` (a redraw has to coincide with its icon — #617: a
    twin on another ladder drew a second, differently sized copy;
    ``icon_size`` stands in where the mirrored band's own ladder is not
    the one to redraw) plus ``icon-allow-overlap`` / ``icon-ignore-placement``
    (declutter-proof, and it never evicts a label); no text. Its paint:
    the ``icon-color`` expression and the ``icon-halo-width`` ladder, the
    halo itself fixed white with no blur — white in every state (hover is
    a plate of its own, :func:`_hover_plate`). The
    plate's zoom range: a plate is cut for exactly its icon band, and the
    twin draws where its plate draws (no key where that is the source's
    own floor — the plate carries none there either). The filter matches
    nothing on ``id_property`` (:func:`matches_nothing`) — and a feature
    with an empty id that slips through it (anonymous clusters) paints
    transparent.

    The layer documents itself in a ``//`` comment (:data:`TWIN_ANNOTATION_KEY`):
    the manifest is derived from the finished layer list
    (:func:`selected_twins_manifest`). The comment also records the
    filter a PREPARED twin admits — ``twin_filter``, by default the icon
    layer's own through :func:`ungated_filter` (its band's split without
    the zoom gate; a template passes the binding token that carries it:
    the icon layer's filter is still a token there). The frontend
    prepares a twin by REPLACING its filter with the icon layer's live
    one minus the gate; a twin that kept the icon layer's zoom clauses
    lost its icon below the floor while its ring stayed (a selected tram
    station at z14, owner 2026-12-25) — the manifest publishes the
    ungated filter so nothing has to be derived (transit floors are
    ``zoom >= n`` clauses, not the ``step`` gates a client strips).
    """
    layout = icon_layer["layout"]
    paint = icon_layer["paint"]
    twin: dict[str, Any] = {
        "//#id": (
            "Selection-plate twin: the icon redrawn ON TOP of its plate, "
            "declutter-proof — matches nothing until the frontend sets the "
            f"filter to the selected place's {id_property} on click"
        ),
        TWIN_ANNOTATION_KEY: {
            "icons": icon_layer["id"],
            "id": id_property,
            "filter": deepcopy(twin_filter)
            if twin_filter is not None
            else ungated_filter(icon_layer.get("filter")),
        },
        "id": f"{plate['id']}{SELECTED_ICON_SUFFIX}",
        "type": "symbol",
        "source": icon_layer["source"],
        "source-layer": icon_layer["source-layer"],
    }
    for key in ("minzoom", "maxzoom"):
        if key in plate:
            twin[key] = deepcopy(plate[key])
    twin["filter"] = matches_nothing(id_property)
    twin["layout"] = {
        "icon-image": deepcopy(layout["icon-image"]),
        "icon-size": deepcopy(layout["icon-size"] if icon_size is None else icon_size),
        "icon-allow-overlap": True,
        "icon-ignore-placement": True,  # never evict basemap labels
    }
    twin["paint"] = {
        "icon-color": deepcopy(paint["icon-color"]),
        "icon-halo-color": _HALO_DEFAULT_COLOR,
        "icon-halo-width": deepcopy(paint["icon-halo-width"]),
        "icon-halo-blur": 0,
        # A twin with an EMPTY id is at rest (the filter above, and the
        # one the frontend restores on deselect): transparent, whatever
        # the filter lets through — the geoplaces tiles' anonymous
        # single-place clusters below a family's raw floor carry
        # ``slug: ''`` and would otherwise light up every twin as an
        # always-drawn icon (the 2026-12-24 restaurant-overlay carpet at
        # z12–13). Named on click (a real id), the twin is opaque.
        "icon-opacity": ["case", ["==", ["get", id_property], ""], 0, 1],
    }
    return twin


def selected_twins_manifest(
    layers: Iterable[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """The ``wd:selected_twins`` entries of a layer list, in document
    order — one per twin layer, read off the twin's own annotation
    (:data:`TWIN_ANNOTATION_KEY`), never a hand-kept table:

    * ``plate`` — the selection plate the twin is raised with (the
      twin's id without its suffix),
    * ``twin`` — the twin layer's id,
    * ``icons`` — the icon layer it redraws,
    * ``id`` — the feature property the frontend sets the twin's filter
      to (``slug`` / ``onestop_id``),
    * ``filter`` — what a prepared twin admits: the icon layer's filter
      without its zoom-dependent clauses (:func:`ungated_filter`) — the
      frontend may take it from here instead of deriving it.

    A document without twins yields ``[]``.
    """
    entries: list[dict[str, Any]] = []
    for layer in layers:
        annotation = layer.get(TWIN_ANNOTATION_KEY)
        if not isinstance(annotation, dict):
            continue
        twin_id = str(layer["id"])
        entries.append(
            {
                "plate": twin_id.removesuffix(SELECTED_ICON_SUFFIX),
                "twin": twin_id,
                "icons": str(annotation["icons"]),
                "id": str(annotation["id"]),
                "filter": deepcopy(annotation.get("filter", True)),
            }
        )
    return entries


def _selected_twins_metadata(layers: list[dict[str, Any]]) -> dict[str, Any]:
    """The manifest root of a document's ``metadata``: the key only when
    the document carries twins (documents without twins stay as they
    were)."""
    manifest = selected_twins_manifest(layers)
    return {SELECTED_TWINS_METADATA_KEY: manifest} if manifest else {}


def _huts_style() -> dict[str, Any]:
    """The huts + availability overlay (:data:`HUTS_STYLE`). Built, not
    a literal: the selection plate, its icon twin and the hut icon are
    three layers of one grammar — the twin is DERIVED from the icon
    layer (:func:`_selected_icon_twin`), so the two cannot drift apart."""
    plate: dict[str, Any] = {
        "id": "wd-huts-selected",
        "type": "circle",
        "source": "wd-huts",
        "source-layer": "huts",
        "layout": {"visibility": "visible"},
        "paint": {
            "circle-blur": 0.7,
            "circle-color": [
                "case",
                ["to-boolean", ["feature-state", "color"]],
                ["feature-state", "color"],
                "#2673bf",
            ],
            "circle-opacity": [
                "case",
                ["boolean", ["feature-state", "selected"], False],
                0.7,
                0,
            ],
            "circle-radius": [
                "interpolate",
                ["linear"],
                ["zoom"],
                7,
                10,
                15,
                40,
            ],
        },
    }
    icon: dict[str, Any] = {
        "id": "wd-huts",
        "type": "symbol",
        "source": "wd-huts",
        "source-layer": "huts",
        "minzoom": 5,
        "layout": {
            "text-field": [
                "case",
                [">", ["get", "type_standard_order"], 25],
                ["get", "name"],
                "",
            ],
            # Legible floor (the old 7px was sub-legible), capped
            # like the basemap's own labels.
            "text-size": [
                "interpolate",
                ["linear"],
                ["zoom"],
                7,
                8.5,
                10,
                11,
                14,
                13.5,
                17,
                15,
            ],
            # The brand label font and the basemap's place/peak label
            # voice; Noto Sans Bold stays as the non-latin fallback.
            "text-font": ["Barlow Semi Condensed SemiBold", "Noto Sans Bold"],
            "text-anchor": "bottom",
            "icon-allow-overlap": True,
            "icon-ignore-placement": True,  # never evict basemap labels
            "text-allow-overlap": False,
            "symbol-sort-key": ["get", "type_standard_order"],
            "icon-overlap": "always",
            "text-overlap": "never",
            "text-optional": True,
            # One glyph at every zoom: the mono shape through the SDF
            # sprite, so the paint props apply everywhere — icon-color
            # tints it with the per-type color from the tiles, icon-halo-*
            # draws the white border. No primitive band (owner decision
            # 2026-12-07: the circles read as clutter next to the tinted
            # glyphs). The regular (non-SDF) ``wd`` sprite is NOT usable
            # here: its SVGs use fill="currentColor", which Martin
            # rasterizes to black, and non-SDF icons ignore icon-color.
            "icon-image": [
                "coalesce",
                [
                    "image",
                    [
                        "concat",
                        "wd-sdf:mono/amenity.",
                        ["get", "type_standard_identifier"],
                    ],
                ],
                ["image", "wd-sdf:mono/amenity.accommodation.unknown"],
            ],
            "icon-size": [
                "interpolate",
                ["linear"],
                ["zoom"],
                7,
                ["*", 0.12, "{{huts.icon_scale}}"],
                9,
                ["*", 0.22, "{{huts.icon_scale}}"],
                11,
                ["*", 0.32, "{{huts.icon_scale}}"],
                13,
                ["*", 0.4, "{{huts.icon_scale}}"],
                16,
                ["*", 0.48, "{{huts.icon_scale}}"],
                20,
                ["*", 0.56, "{{huts.icon_scale}}"],
            ],
            "visibility": "visible",
        },
        "paint": {
            # SDF runtime tinting: type color from the tiles, white
            # border around it.
            "icon-color": [
                "coalesce",
                ["get", "type_standard_color"],
                "#718096",
            ],
            "icon-halo-color": "#ffffff",
            # Halo width is ABSOLUTE device pixels — it does NOT
            # scale with icon-size (style spec). A constant 2px on
            # the ~14px glyphs around z9 (icon-size 0.3) merged the
            # per-stroke outlines into one solid white plate; the
            # same 2px only becomes a thin border at z13+ (36-48px
            # glyphs) — the “plate at mid zoom, gone when zoomed
            # in” bug. The ladder tracks the icon-size ramp so the
            # border stays proportionally thin at every zoom.
            "icon-halo-width": [
                "interpolate",
                ["linear"],
                ["zoom"],
                7,
                0.35,
                9,
                0.5,
                11,
                0.7,
                13,
                0.9,
                16,
                1.2,
                20,
                1.5,
            ],
            # No blur: the 0.15 fade made the border read as a soft
            # translucent glow (and added to the SDF softness).
            "icon-halo-blur": 0,
            # Semi-transparent when zoomed out, full opacity when
            # zoomed in.
            "icon-opacity": [
                "interpolate",
                ["linear"],
                ["zoom"],
                5,
                0.7,
                10,
                0.8,
                13,
                0.9,
                16,
                1,
            ],
            "text-opacity": ["step", ["zoom"], 0, 7, 1],
            # Forest-deep (#224E3B) marks hut names as the product's
            # own objects; halo = the style's standard pale
            # green-white (AA on light imagery).
            "text-color": "#224E3B",
            "text-halo-width": 1.2,
            "text-halo-color": "rgba(242, 247, 244, 0.9)",
            "text-translate": [
                "interpolate",
                ["linear"],
                ["zoom"],
                7,
                ["literal", [0, -5]],
                20,
                ["literal", [0, -24]],
            ],
        },
    }
    layers: list[dict[str, Any]] = [
        _occupation_day_layer(0),
        _occupation_day_layer(1),
        _occupation_day_layer(2),
        _occupation_day_layer(3),
        {
            "id": "wd-huts-occupation",
            "type": "circle",
            "source": "wd-bookings",
            "source-layer": "availability",
            "maxzoom": 13,
            "layout": {"visibility": "visible"},
            "paint": {
                "circle-color": _avail_colors(0),
                "circle-radius": [
                    "interpolate",
                    ["linear"],
                    ["zoom"],
                    7,
                    4,
                    9,
                    10,
                    20,
                    60,
                ],
                "circle-opacity": [
                    "interpolate",
                    ["linear"],
                    ["zoom"],
                    4,
                    0.8,
                    8,
                    0.6,
                    9,
                    0.5,
                    11,
                    0,
                ],
            },
        },
        # plate, twin, icon: the twin sits right after its plate (the
        # accommodations document's order); the frontend raises both at
        # runtime anyway.
        plate,
        _selected_icon_twin(plate=plate, icon_layer=icon),
        icon,
    ]
    return {
        "version": 8,
        "name": "huts",
        "sources": {
            "wd-huts": {
                "type": "vector",
                # Inline tiles (not the TileJSON link) so the served style
                # can carry the serve-time ``?v=`` asset version on every
                # tile URL — Martin's TileJSON builds its own tiles list and
                # a version on the link would never reach it. minzoom 5 /
                # maxzoom 16 mirror the Martin table config (z5 = the
                # full-country overlay floor, OVERLAY_MIN_ZOOM).
                # MLT v1: the .mlt URL space (tile-router → Martin serve-time
                # conversion, `convert_to_mlt` in martin.yaml) plus the
                # MapLibre decoder marker. Pairing contract (tested): a
                # .mlt tiles template always ships with ``encoding: mlt``.
                "tiles": ["{{env:MARTIN_TILE_URL}}/huts/{z}/{x}/{y}.mlt"],
                "encoding": "mlt",
                "minzoom": 5,
                # Overzoom cap (matches the Martin table): symbols re-place
                # instantly from z9 ancestors on deeper zooms — no new tiles,
                # so zoom icon updates never queue behind basemap/terrain loads.
                "maxzoom": 9,
                "promoteId": "slug",
            },
            "wd-bookings": {
                # Martin ``availability`` function source (backend #341):
                # get_availability_for_tiles — one MVT feature per hut, the
                # per-day series flattened into dN_* scalar props. ``{{date}}``
                # is the runtime date token (frontend resolves it and pushes
                # tile-URL updates on date changes via setTiles); days=4
                # matches the four day-column layers; below zoom 7 the server
                # serves only day 0. maxzoom 9: deeper zooms overzoom the z9
                # tiles client-side (no further requests).
                # MLT v1 like wd-huts: explicit .mlt URL space (tile-router
                # strips the suffix and keeps the date/days query) plus the
                # MapLibre decoder marker. Pairing contract (tested): a .mlt
                # tiles template always ships with ``encoding: mlt``.
                "type": "vector",
                "tiles": [
                    "{{env:MARTIN_TILE_URL}}/availability/{z}/{x}/{y}.mlt?date={{date}}&days=4"
                ],
                "encoding": "mlt",
                "promoteId": "slug",
                "minzoom": 5,
                "maxzoom": 9,
            },
        },
        "sprite": [
            # Martin serves the DB-synced category sprites; the combined URL
            # merges accommodation + availability under the "wd" id, and the
            # SDF variant carries runtime-tintable mono silhouettes.
            {
                "id": "wd",
                "url": "{{env:MARTIN_TILE_URL}}/sprite/accommodation,availability",
            },
            {"id": "wd-sdf", "url": "{{env:MARTIN_TILE_URL}}/sdf_sprite/accommodation"},
        ],
        "glyphs": GLYPHS,
        "layers": layers,
        "metadata": {
            "wd:slot_layers": [
                "wd-huts-occupation-day0",
                "wd-huts-occupation-day1",
                "wd-huts-occupation-day2",
                "wd-huts-occupation-day3",
                "wd-huts-occupation",
                "wd-huts-selected",
                "wd-huts-selected-icon",
                "wd-huts",
            ],
            **_selected_twins_metadata(layers),
        },
    }


HUTS_STYLE: dict[str, Any] = _huts_style()


def _huts_style_subset() -> dict[str, Any]:
    """Build the subset twin of ``HUTS_STYLE`` (Leaflet fallback).

    Deliberate surgery, not a blanket copy — the full document's seven
    layers sort into three classes against subset v0.1:

    * **kept verbatim** (minus the default ``layout.visibility``):
      ``wd-huts-occupation`` — the availability disc, whose
      ``match``-on-``d0_status`` color is the proven-expressible core
      the fallback's status palette consumes. Both vector MLT sources
      stay (the fallback reads ``wd-bookings`` for availability), with
      ``promoteId`` stripped (clients key features by the
      tile-provided id).
    * **kept trimmed**: ``wd-huts`` — the per-category icon ladder
      (``step``/``coalesce``/``image``/``concat``), the label text
      (``>`` comparison in ``text-field``) and SDF halo paints are
      outside the whitelist. The twin keeps a STATIC fallback sprite
      (``wd-sdf:mono/amenity.accommodation.unknown``, runtime-tinted per type
      via a ``case``/``has``/``get`` ``icon-color``), bakes the
      ``icon-size`` zoom ladder at the default multiplier (the
      ``huts.icon_scale`` parameter rides on ``*``, not whitelisted),
      and drops text entirely — the fallback draws labels itself via
      canvas fonts, and per-category icons client-side
      (``config.clustering``'s ``iconProperty``).
    * **dropped**: the ``wd-huts-occupation-day0..3`` strip columns
      (``<``/``concat``/``to-string``/``image`` — the fallback renders
      the per-day detail in its own panel) and ``wd-huts-selected``
      (``feature-state`` — selection is app-driven client state, not
      style).
    """
    occupation = next(
        layer for layer in HUTS_STYLE["layers"] if layer["id"] == "wd-huts-occupation"
    )
    huts = next(layer for layer in HUTS_STYLE["layers"] if layer["id"] == "wd-huts")
    return {
        "version": 8,
        "name": "huts",
        "sources": {
            source_id: {
                key: value for key, value in source.items() if key != "promoteId"
            }
            for source_id, source in HUTS_STYLE["sources"].items()
        },
        "sprite": deepcopy(HUTS_STYLE["sprite"]),
        "glyphs": GLYPHS,
        "layers": [
            {
                key: deepcopy(value)
                for key, value in occupation.items()
                if key != "layout"
            },
            {
                **{
                    key: deepcopy(value)
                    for key, value in huts.items()
                    if key not in ("layout", "paint")
                },
                "layout": {
                    "icon-allow-overlap": True,
                    "icon-ignore-placement": True,  # never evict basemap labels
                    "icon-image": "wd-sdf:mono/amenity.accommodation.unknown",
                    "icon-size": [
                        "interpolate",
                        ["linear"],
                        ["zoom"],
                        7,
                        0.1,
                        9,
                        0.3,
                        11,
                        0.55,
                        13,
                        0.75,
                        16,
                        1.0,
                        20,
                        1.25,
                    ],
                },
                "paint": {
                    "icon-color": [
                        "case",
                        ["has", "type_standard_color"],
                        ["get", "type_standard_color"],
                        "#718096",
                    ],
                    "icon-opacity": deepcopy(huts["paint"]["icon-opacity"]),
                },
            },
        ],
        "metadata": {"wd:slot_layers": ["wd-huts-occupation", "wd-huts"]},
    }


#: Subset twin of HUTS_STYLE — derived once at import so a future
#: non-whitelisted key in the surviving layers fails the seed gate
#: loudly instead of the twin silently drifting (transport-stops
#: pattern, #443).
HUTS_STYLE_SUBSET: dict[str, Any] = _huts_style_subset()


# ── Accommodations overlay (geoplaces function source via Martin) ───

#: The Martin function source id (``functions.geoplaces`` in
#: ``tile_server/config/martin.yaml``): ``get_geoplaces_for_tiles``
#: serves one feature per public+active categorized place with
#: SERVER-side clustering below the raw floor (count>1 features are
#: grid clusters of the primary category; the transition zone graduates
#: high-importance POIs raw early). Tile URL params (see the martin.yaml
#: comment block / ``geometries/models/tiles_view.py`` for the full
#: contract):
#:   category_tree=accommodation  subtree filter — the OSM import links
#:                                LEAF categories only (hotel, campgr,
#:                                …), the filter matches the linked
#:                                category's kind, contract group or
#:                                domain, so the whole accommodation
#:                                group (under the amenity domain) is one
#:                                param
#:   fields=…                    flat color/parent_slug/category_identifier
#:                                props + the categories array; sources
#:                                stay off (place detail is fetched by
#:                                slug)
#:   max_label_zoom=11            names ride the tiles from z11 (default
#:                                14 — labels are the point of this
#:                                overlay)
#:   cluster_max_zoom=7            full clustering z5–z7, transition
#:                                z8–z9 (isolated points go raw early),
#:                                every place individual from z10 — the
#:                                function default (6) graduated clusters
#:                                one zoom too early for a z5-floor
#:                                overlay (default offset 2 kept)
#:   cache_ttl_days=1             DB tile cache TTL — a POI edit shows
#:                                within a day without manual purges
#: The URL carries a query string; geoplaces is REGISTERED in
#: ``VERSIONED_TILE_SOURCES`` so the serve-time asset versioning still
#: appends ``&v=`` (a data re-seed rotates it; freshness is bounded by
#: the TTL + the 1-day edge cache_control between rotations).
GEOPLACES_SOURCE = "geoplaces"
ACCOMMODATIONS_SOURCE_ID = "wd-accommodations"

#: Sprite pack: the SDF mono+primitive silhouettes of the accommodation
#: collection (the same pack the huts overlay loads as ``wd-sdf``),
#: under this overlay's OWN id — sprite ids are add-once on the
#: frontend, a shared id would let whichever pack loads first shadow the
#: other (transport lesson, see TRANSPORT_SPRITE_ID).
ACCOMMODATIONS_SPRITE_ID = "wd-sdf-accommodations"
#: Full profile (SDF pack, runtime-tinted)
ACCOMMODATIONS_ICON_FALLBACK = (
    "wd-sdf-accommodations:mono/amenity.accommodation.unknown"
)
#: Subset twin (REGULAR pack — Leaflet rasterizes sheets as images)
ACCOMMODATIONS_ICON_FALLBACK_SUBSET = (
    "wd-accommodations:mono/amenity.accommodation.unknown"
)
#: The overlay's ``icon_scale`` parameter, on every stop of the
#: individual icon ladder AND its selected-icon twin (:func:`
#: accommodations_style`); the subset twin bakes the ladder (the
#: whitelist has no ``*``).
ACCOMMODATIONS_ICON_SCALE_TOKEN = "{{accommodations.icon_scale}}"

#: Flat primary-category props the tiles carry (mirror of the function's
#: raw/cluster projections).
_ACCOMMODATION_COUNT_FILTER = ["==", ["get", "count"], 1]
_ACCOMMODATION_CLUSTER_FILTER = [">", ["get", "count"], 1]


# ── POI icon sizes in CSS pixels (owner 2026-12-24: "icons smaller") ──
#
# Every POI ladder below is authored in the CSS pixels the drawn GLYPH
# should measure and converted to ``icon-size`` here. The SDF sheets the
# packs serve (staging/production, measured 2026-12-24) lay their 48 px
# art in a 60 px cell and the drawn glyph is 44–52 px — 46 on average —
# so ``icon-size`` 0.26 draws a 12 px glyph inside a ~16 px collision
# box. (Lane databases seeded from older exports still carry the
# 54 px placeholder pins; they draw the same box, a slightly larger
# glyph.) One swap point for the owner's taste variants:
#: :data:`ICON_SIZE_VARIANT`.
POI_SPRITE_GLYPH_PX: float = 46.0

#: ``"default"`` — the owner's sizes (presence 10 → 11 → 12 px, overlay raw
#: icons 20 → 24 → 26 px); ``"large"`` — the UX advisor's presence variant
#: (12 → 13 → 14 px, same overlay), captured once for comparison;
#: ``"compact"`` — the owner's fallback when the overlay plate makes the
#: raw icons read heavier than the presence (overlay 18 → 22 px). One edit,
#: every ladder follows; the constants are the documented numbers.
ICON_SIZE_VARIANT: str = "default"

#: Presence glyph: 10 px at the family's first zoom → 11 px at z16 → 12 px
#: at z17+ (owner 2026-12-24: "icons smaller"; today's presence drew
#: 0.30→0.38 = 14–17 px; the advisor's 12→14 px is the ``large`` variant).
_PRESENCE_ICON_CSS: dict[str, tuple[tuple[int, float], ...]] = {
    "default": ((12, 10), (16, 11), (17, 12)),
    "large": ((12, 12), (16, 13), (17, 14)),
    "compact": ((12, 10), (16, 11), (17, 12)),
}

_OVERLAY_ICON_DEFAULT: tuple[tuple[int, float], ...] = (
    (7, 8),
    (9, 11),
    (11, 14),
    (13, 17),
    (14, 20),
    (15, 24),
    (17, 26),
    (20, 28),
)

#: Overlay raw glyph: 20 px at the raw floor → 24 px at z15 → 26 px at
#: z17+ (plated, interactive — a tap target); the cluster band below the
#: raw floor rides the same ladder (8 / 11 / 14 / 17 px at z7 / 9 / 11 /
#: 13). Today's ten POI overlays drew 0.12→0.56 (5.5→26 px, 18–22 px at
#: z13–16); the accommodations overlay rode 0.75→1.25 (34→57 px).
_OVERLAY_ICON_CSS: dict[str, tuple[tuple[int, float], ...]] = {
    "default": _OVERLAY_ICON_DEFAULT,
    "large": _OVERLAY_ICON_DEFAULT,
    "compact": (
        (7, 7),
        (9, 10),
        (11, 12.5),
        (13, 15),
        (14, 18),
        (15, 21),
        (17, 22),
        (20, 24),
    ),
}


def _icon_size(css_px: float) -> float:
    """``icon-size`` that draws a ``css_px`` glyph (:data:`POI_SPRITE_GLYPH_PX`)."""
    return round(css_px / POI_SPRITE_GLYPH_PX, 3)


def _css_ladder(css: tuple[tuple[int, float], ...]) -> list[tuple[int, float]]:
    return [(zoom, _icon_size(px)) for zoom, px in css]


#: Absolute zoom ladders shared by every POI overlay — a marker is the
#: same size at the same zoom whatever the overlay's floor (MapLibre
#: clamps below the first stop). The clusters layer, the raw layer and
#: its selected-icon twin all ride this one ladder.
_AMENITY_ICON_SIZE_STOPS: list[tuple[int, float]] = _css_ladder(
    _OVERLAY_ICON_CSS[ICON_SIZE_VARIANT]
)

#: The accommodations overlay's INDIVIDUAL icons (``wd-accommodations``)
#: and their selected-icon twin ride the shared overlay ladder since
#: 2026-12-24 (owner: "review the actual overlay styles — size and
#: when"; the 2026-11-23 owner-tuned 0.1→1.25 drew 5→57 px). The twin is a
#: redraw of that very icon on its selection plate — never change the
#: twin on its own (:func:`_selected_icon_twin` derives it).
_ACCOMMODATIONS_ICON_SIZE_STOPS: list[tuple[int, float]] = _AMENITY_ICON_SIZE_STOPS

#: The PASSIVE presence glyph ladder (:data:`_PRESENCE_ICON_CSS`).
_PRESENCE_ICON_SIZE_STOPS: list[tuple[int, float]] = _css_ladder(
    _PRESENCE_ICON_CSS[ICON_SIZE_VARIANT]
)

#: The interactive overlays' raw-icon glyph ladder (the POI and
#: accommodations overlays take :data:`_AMENITY_ICON_SIZE_STOPS`, which
#: carries the same stops in front of the raw floor for their clusters;
#: the transport overlay's icon bands take this one — nothing of theirs
#: draws below z13).
_OVERLAY_ICON_SIZE_STOPS: list[tuple[int, float]] = [
    stop for stop in _AMENITY_ICON_SIZE_STOPS if stop[0] >= 14
]

#: Cluster nodes render the SAME per-kind icon as individuals, NO
#: count text — just a little bigger, linear in the member count: 1.1×
#: at count 2 → 1.4× at count ≥ 8 (owner 2026-12-27: "I don't like the
#: number position. Don't show the number. Just a little bigger (1.1 to
#: 1.4×, max 8)"; supersedes the count badge of 2026-12-24). MapLibre
#: ``interpolate`` clamps beyond the outer stops; membership itself
#: comes from ``GET /v1/geoplaces/near`` on click, never from the tile.
_CLUSTER_COUNT_SCALE: list[Any] = [
    "interpolate",
    ["linear"],
    ["get", "count"],
    1,
    1.0,
    2,
    1.1,
    8,
    1.4,
]


def _cluster_icon_size(
    stops: list[tuple[int, float]], multiplier: Any = None
) -> list[Any]:
    """Cluster icon-size: zoom ladder with per-stop count scaling.

    ``["zoom"]`` may only feed a TOP-LEVEL ``interpolate``/``step`` —
    the naive ``["*", zoom-ladder, count-scale]`` product is rejected
    by MapLibre's validator (staging incident 2026-11-06: every
    full-profile POI overlay served an "invalid style document";
    styl's ruleset did not flag it, the frontend's validator did).
    Multiplying each stop VALUE by the count scale is the equivalent
    legal composite (stop values may be data expressions).
    """
    flat: list[Any] = []
    for zoom, size in stops:
        factors: list[Any] = [size]
        if multiplier is not None:
            factors.append(multiplier)
        factors.append(_CLUSTER_COUNT_SCALE)
        flat.extend((zoom, ["*", *factors]))
    return ["interpolate", ["linear"], ["zoom"], *flat]


#: Subset twins cannot multiply the zoom ladder by the count scale
#: (the Leaflet-class whitelist has no ``*`` operator) — their cluster
#: icons render ~1.35× the raw size at every zoom, count-independent
#: (degraded profile; the full profile scales by count).
_AMENITY_CLUSTER_ICON_SIZE_STOPS: list[tuple[int, float]] = [
    (zoom, round(size * 1.35, 3)) for zoom, size in _AMENITY_ICON_SIZE_STOPS
]


#: feature-state hover condition (boolean type-assertion with a
#: False default — the expression form ``["case"]`` conditions use)
_HOVER_STATE: list[Any] = [
    "boolean",
    ["feature-state", "hovered"],
    False,
]

#: feature-state selection condition (same form). SELECTED WINS OVER
#: HOVERED in the plate-ring expressions: a selected plate never takes
#: the neutral hover ring while it is hovered (owner 2026-12-18:
#: "sometimes a selected icon changes line width or color. This should
#: never happen — only the ring"). The clients keep a selected feature
#: from being hovered, but a stray ``hovered`` state (a touch tap, a
#: client that does not know the rule) must not recolor a selected icon
#: either — the plate + ring (and the selected-icon twin) stay the only
#: active signals, in every renderer.
_SELECTED_STATE: list[Any] = [
    "boolean",
    ["feature-state", "selected"],
    False,
]

# The halo color (:data:`_HALO_DEFAULT_COLOR`, defined with the selection
# twins it is the fixed halo of) is white in EVERY state — hovered or
# selected. Hover is the white plate + a neutral ring
# (:func:`_hover_plate`), never a halo recolour.


#: Hover ring: a NEUTRAL dark ring (owner 2026-12-24: hover recolouring
#: the halo to the icon's own colour made the icon look "fat"). Hover
#: lifts the icon on a white plate like a selection does, but with this
#: neutral ring — the selected plate keeps its category (or accent) ring —
#: so hover never reads as selected, and nothing changes size. The halo
#: stays white in every state.
_HOVER_RING_COLOR = "#2d3748"

#: Hover ring width (px), flat.
_HOVER_RING_WIDTH = 1.5

#: A hover plate's id: the selection plate's id with ``-selected``
#: replaced by this (``wd-x-selected`` → ``wd-x-hover``,
#: ``transport-stops-selected-detail`` → ``transport-stops-hover-detail``).
HOVER_PLATE_SUFFIX = "-hover"


def _selected_opacity() -> list[Any]:
    """``circle-opacity`` / ``circle-stroke-opacity`` of a selection plate:
    1 while ``selected``, 0 otherwise (the stroke opacity is gated
    separately — it defaults to 1 and would render a ring for EVERY
    feature, the 2026-11-07 blue-ring storm)."""
    return ["case", _SELECTED_STATE, 1, 0]


def _ring_width_ladder(stops: tuple[float, ...]) -> list[Any]:
    """``circle-stroke-width`` ladder of a selection plate (flat
    ``zoom, width, …`` stops)."""
    return ["interpolate", ["linear"], ["zoom"], *stops]


def _hover_plate_id(selected_plate_id: str) -> str:
    return selected_plate_id.replace("-selected", HOVER_PLATE_SUFFIX, 1)


def _hover_plate(
    selected_plate: Mapping[str, Any], icons: Mapping[str, Any]
) -> dict[str, Any]:
    """The HOVER plate of a selection plate: white disc + the neutral
    :data:`_HOVER_RING_COLOR` ring under the icon, ``feature-state``
    ``hovered`` and not ``selected`` (a selected feature shows its
    selection plate; selected beats hovered, owner 2026-12-18).

    A layer of its own — NOT a branch of the selection plate: the frontend
    raises every selection plate and its icon twin to the top of the
    style (they must draw over everything for an instant selection), where
    a hover disc would cover the very icon it should lift. This one is
    not in the twin manifest and stays where the document puts it — right
    BELOW the layers of the icons it lifts — so the icon draws over it.
    Same source, source layer and radius as the plate it mirrors: no size
    change, and no symbol is re-placed (a circle layer takes no part in
    symbol placement).

    ``icons`` is the icon layer the plate lifts, and the plate's ZOOM
    RANGE and FILTER are that layer's — NOT the selection plate's, which
    are deliberately wider (no floor, no gate: a place picked from the
    chooser shows its ring at any zoom, :func:`_presence_plate`). The
    two plates are not queried alike: the frontend claims no ``-selected``
    plate or twin as a tap target, but every ``*-hover`` beside its icon
    layer, and MapLibre's ``queryRenderedFeatures`` answers with an
    opacity-0 circle at every zoom (owner 2026-12-25, preview at Brig
    z12.78: "I can click stuff which is not visible" — a tap on empty
    map opened a bus stop whose icons start at z16). Hover can only
    happen on a rendered icon, so the plate exists exactly where its icon
    does: never below the floor, never below the importance gate
    (:func:`_overlay_hover_plate` joins an overlay's two icon layers)."""
    paint = selected_plate["paint"]
    hovered_only: list[Any] = ["case", _SELECTED_STATE, 0, _HOVER_STATE, 1, 0]
    layer: dict[str, Any] = {
        "//#id": "Hover plate: white circle + NEUTRAL ring under the icon, "
        "opacity-gated on feature-state hovered (never selected) - the "
        "icon is not recoloured, resized or moved; its icon layer's zoom "
        "range and filter (a tap target: it exists exactly where the icon draws)",
        "id": _hover_plate_id(selected_plate["id"]),
        "type": "circle",
        "source": selected_plate["source"],
        "source-layer": selected_plate["source-layer"],
    }
    for key in ("minzoom", "maxzoom", "filter"):
        if key in icons:
            layer[key] = deepcopy(icons[key])
    layer["layout"] = {"visibility": "visible"}
    layer["paint"] = {
        "circle-blur": 0,
        "circle-color": "#ffffff",
        "circle-opacity": hovered_only,
        # stroke opacity gated separately (it defaults to 1)
        "circle-stroke-opacity": deepcopy(hovered_only),
        "circle-stroke-color": _HOVER_RING_COLOR,
        "circle-stroke-width": _HOVER_RING_WIDTH,
        "circle-radius": deepcopy(paint["circle-radius"]),
    }
    return layer


def _overlay_hover_plate(
    selected_plate: Mapping[str, Any],
    *,
    clusters: Mapping[str, Any],
    raw: Mapping[str, Any],
) -> dict[str, Any]:
    """The hover plate of an overlay with TWO icon layers — the
    server-side clusters (``count > 1``, from the overlay floor) and the
    gated raw icons (their own floor, the zoom × importance gate): the
    plate exists where EITHER draws. Its floor and the cluster branch of
    its filter come from ``clusters`` (the overlay's own floor, the lower
    one); a raw place lifts only from the raw layer's floor AND through
    its filter. The floor condition is not redundant: below the raw floor
    the tile function clusters everything, and a one-place grid cell is
    an anonymous ``count: 1`` feature that NEITHER icon layer draws yet
    the raw filter alone would let through (the known gap in the
    :func:`_selected_icon_twin` docstring)."""
    hover = _hover_plate(selected_plate, clusters)
    hover["filter"] = [
        "any",
        deepcopy(clusters["filter"]),
        [
            "all",
            [">=", ["zoom"], deepcopy(raw["minzoom"])],
            deepcopy(raw["filter"]),
        ],
    ]
    return hover


#: Selection ring color (transport): a FIXED accent — deliberately NOT
#: the mode color, so the active state never reads as a bigger hover
#: (owner 2026-11-16; hover is a neutral ring since 2026-12-24; the
#: selected plate + this ring is the only active signal). Same accent
#: the accommodation overlays use as their ring fallback.
_TRANSPORT_SELECTED_RING = "#2673bf"


def _size_ladder(stops: list[tuple[int, float]]) -> list[Any]:
    """Flatten (zoom, size) stops into an interpolate expression."""
    flat: list[Any] = []
    for zoom, size in stops:
        flat.extend((zoom, size))
    return ["interpolate", ["linear"], ["zoom"], *flat]


def _scaled_size_ladder(stops: list[tuple[int, float]], multiplier: Any) -> list[Any]:
    """Zoom ladder with ``multiplier`` on every stop value —
    ``["*", size, multiplier]``, the shape the ``icon_scale`` parameter
    rides on (:func:`_cluster_icon_size` is this plus the count scale).
    """
    flat: list[Any] = []
    for zoom, size in stops:
        flat.extend((zoom, ["*", size, multiplier]))
    return ["interpolate", ["linear"], ["zoom"], *flat]


#: The SDF icon halo ladders (screen px). The halo is cut from the
#: sprite's SDF buffer at ``halo / icon-size`` sprite px: a halo tuned for
#: the old 15–20 px glyphs grew past the buffer on today's 10–12 px
#: presence glyphs and merged into a white box at z17–18 (owner
#: 2026-12-24). Never more than ~5 % of the glyph on the overlays
#: (20–28 px), ~8 % on the presence (10–17 px).
_AMENITY_HALO_STOPS: list[tuple[int, float]] = [
    (7, 0.3),
    (9, 0.4),
    (11, 0.5),
    (13, 0.7),
    (14, 0.8),
    (16, 1.0),
    (20, 1.2),
]
#: Passive presence: 0.5 px at the family's first zoom → 0.8 px at z16 →
#: 1 px from z17 (glyphs of 10–12 px, transit stations up to 17 px).
_PRESENCE_HALO_STOPS: list[tuple[int, float]] = [
    (12, 0.5),
    (16, 0.8),
    (17, 1.0),
]
_AMENITY_TEXT_SIZE_STOPS: list[tuple[int, float]] = [
    (11, 10),
    (14, 11.5),
    (17, 13),
]

#: Collision breathing room of the PASSIVE presence icons (``icon-padding``
#: is a zoom expression): the main lever against the icon carpet — a
#: 12 px glyph at z14 claims a 24 px box (advisor 2026-12-27, the
#: priority-based strategy: 6 px at z12–14, 5 at z15, 3 at z16, 2 at
#: z17+; the rail/metro stations and halts keep 3 px of their own).
#: Expected Bern presence-only counts ≈ 18 / 27 / 37 / 49 at z13–16.
_PRESENCE_ICON_PADDING: list[Any] = [
    "interpolate",
    ["linear"],
    ["zoom"],
    12,
    6,
    14,
    6,
    15,
    5,
    16,
    3,
    17,
    2,
]

#: The interactive overlays' raw icons are bigger and fewer by choice —
#: a tighter padding keeps them visibly denser than the presence. 3 px
#: at z12–13 (advisor 2026-12-27: the Eyholz markets sit 8–16 px from the
#: rank-14 "Eyholz" keeper dot and lost to its label box at 4 px), the
#: former ladder from z14 (3.2 → 2 at z17).
_OVERLAY_ICON_PADDING: list[Any] = [
    "interpolate",
    ["linear"],
    ["zoom"],
    12,
    3,
    13,
    3,
    14,
    3.2,
    17,
    2,
]


def _poi_sort_key() -> list[Any]:
    """Ascending sort (MapLibre places the lowest key first, and the first
        placed symbol wins a collision): ``-(importance × 10 + 5 when the
        place has a name)`` — importance first, named places win the ties
    #: inside one kind (importance is quantized per kind, so this is the
    #: only within-kind order there is; a cluster feature carries its
    #: members' maximum importance)."""
    return [
        "-",
        0,
        [
            "+",
            ["*", 10, ["get", "importance"]],
            [
                "case",
                [">", ["length", ["coalesce", ["get", "name"], ""]], 0],
                5,
                0,
            ],
        ],
    ]


def _cluster_sort_key() -> list[Any]:
    """The CLUSTER layers' sort key — the raw icons' key the other way
    round: ``importance × 10 + 5 when named``. Clusters always draw and
    never claim space (owner 2026-12-27: one icon per cell, a few per
    screen, in the overlay slot under the keepers — nothing evicts them
    and they evict nothing), so the key decides no collision but the
    DRAW order of the cells that overlap at low zoom (50 m cells are a
    few px apart at z10–11): MapLibre draws the higher key on top, so
    the cluster on the more important members wins the stack."""
    return _poi_sort_key()[2]


def _plate_radius(stops: list[tuple[int, float]]) -> list[Any]:
    """``circle-radius`` ladder hugging an icon ladder: half the drawn
    glyph + 3 px, scaled by the count scale so a selected cluster plates
    correctly (count 1 → the identity). The overlay plates were cut as
    24 × icon-size + 3 for the pre-2026-12-24 ladders."""
    flat: list[Any] = []
    for zoom, size in stops:
        flat.extend(
            (
                zoom,
                [
                    "*",
                    round(size * POI_SPRITE_GLYPH_PX / 2 + 3, 2),
                    _CLUSTER_COUNT_SCALE,
                ],
            )
        )
    return ["interpolate", ["linear"], ["zoom"], *flat]


def _glyph_plate_radius(stops: list[tuple[int, float]]) -> tuple[float, ...]:
    """``_presence_plate`` radius stops (a flat tuple): half the drawn
    glyph + 3 px at the icon ladder's zooms."""
    flat: list[float] = []
    for zoom, size in stops:
        flat.extend((zoom, round(size * POI_SPRITE_GLYPH_PX / 2 + 3, 2)))
    return tuple(flat)


def _presence_plate_radius() -> tuple[float, ...]:
    """The presence plates' radius stops: :func:`_glyph_plate_radius` of
    the presence ladder."""
    return _glyph_plate_radius(_PRESENCE_ICON_SIZE_STOPS)


#: Transit glyphs by layer (owner 2026-12-24, twice: "the presence
#: transport icons are too small", then "increase a bit"): rail and metro
#: 15 px at z12 → 17 px from z15; every other station mode (lifts, ferry,
#: tram, trolleybus, bus stations) 14 px → 16 px from z16; bus stops
#: 12 px at their z16 floor → 13 px from z17.
_TRANSIT_MAIN_ICON_SIZE_STOPS: list[tuple[int, float]] = _css_ladder(
    ((12, 15), (15, 17))
)
_TRANSIT_OTHER_ICON_SIZE_STOPS: list[tuple[int, float]] = _css_ladder(
    ((12, 14), (16, 16))
)
_TRANSIT_STOPS_ICON_SIZE_STOPS: list[tuple[int, float]] = _css_ladder(
    ((16, 12), (17, 13))
)


#: The POI label grammar (advisor 2026-12-24): upright, family-hued text
#: next to its icon. ``text-variable-anchor`` + ``text-radial-offset``
#: (0.8 em — 0.6 touched the icon edge) lets a name try four sides of
#: its icon; ``text-optional`` (the layer carries the icon too) drops a
#: name that would collide and never the icon; 8 em × 1.1 line height
#: wraps long names to two lines. The label zoom rides the layer's
#: ``text-size`` step (0 below it).
_POI_TEXT_FONT: list[str] = ["Barlow Semi Condensed Regular", "Noto Sans Regular"]
_POI_TEXT_HALO_COLOR = "#f2f7f4"
#: Label color = the icon's color (the kind's own, then the family's):
#: police named red under a blue icon read as two places.
_POI_TEXT_COLOR: list[Any] = [
    "coalesce",
    ["get", "color"],
    ["get", "parent_color"],
    "#5a6472",
]


#: The label anchor policy, the same everywhere (owner 2026-12-27): a
#: MapLibre anchor names the side of the TEXT that touches the icon —
#: ``left`` puts the name RIGHT of the icon, ``right`` LEFT of it,
#: ``bottom`` ABOVE, ``top`` BELOW. The name goes right of the icon
#: first, then left, then it DROPS (``text-optional`` keeps the icon);
#: never above or below (the owner's taste call, flagged in the PR:
#: below the icon is equally conventional — Mapy does it). The radial
#: offset: presence 0.8 em, the rail/metro stations 1.0, the overlays a
#: zoom ladder (:data:`OVERLAY_LABEL_OFFSET`).
LABEL_ANCHORS: list[Any] = ["left", "right"]
PRESENCE_LABEL_OFFSET: float = 0.8
RAIL_LABEL_OFFSET: float = 1.0
#: The overlays' name field: EMPTY below z14 (advisor 2026-12-27) — the
#: overlay slot sits above the village labels, and a symbol's name
#: collides as surely as its icon; an empty text-field places no text box
#: (``text-opacity: 0`` would). The tile function trims names at its own
#: ``max_label_zoom`` anyway.
OVERLAY_NAME_ZOOM: int = 14
_OVERLAY_NAME_FIELD: list[Any] = ["step", ["zoom"], "", 14, ["get", "name"]]
OVERLAY_LABEL_OFFSET: list[Any] = [
    "interpolate",
    ["linear"],
    ["zoom"],
    12,
    1.0,
    14,
    1.1,
    15,
    1.25,
]


def _poi_text_layout(
    text_size: list[Any],
    font: list[Any] | None = None,
    offset: Any = PRESENCE_LABEL_OFFSET,
) -> dict[str, Any]:
    return {
        "text-field": ["coalesce", ["get", "name"], ""],
        "text-font": deepcopy(font if font is not None else _POI_TEXT_FONT),
        "text-size": text_size,
        "text-variable-anchor": deepcopy(LABEL_ANCHORS),
        "text-radial-offset": deepcopy(offset),
        "text-justify": "auto",
        "text-optional": True,
        "text-padding": 2,
        "text-max-width": 8,
        "text-line-height": 1.1,
    }


def _poi_text_paint(color: list[Any]) -> dict[str, Any]:
    """Label paint: the family's own (darkened, ≥ 4.5:1 on the pale
    basemap) hue — the tiles' ``parent_color`` falls back to the place's
    ``color`` — on a 1.5 px halo in the basemap background color."""
    return {
        "text-color": deepcopy(color),
        "text-halo-color": _POI_TEXT_HALO_COLOR,
        "text-halo-width": 1.5,
        "text-halo-blur": 0,
    }


def _poi_label_text_size(
    label_zoom: int | str,
    early: tuple[int | str, list[Any] | str] | None = None,
    min_importance: int | str | None = None,
) -> list[Any]:
    """``text-size`` of an icon+text layer: 0 until the names start,
    11 px then, 12 px from z17. ``early`` names a subset (condition) that
    is labelled from an earlier zoom (``(zoom, condition)``); one
    ``step`` with data-dependent stop values — a second zoom-based step
    in the same expression is rejected by the style spec.
    ``min_importance`` (a number or a binding token) keeps the names of
    the less important places off the map — their icons stay (importance
    is quantized per kind: it separates kinds, not places within one)."""
    later = _poi_label_later_zoom(label_zoom)

    def sized(size: int) -> Any:
        if min_importance is None:
            return size
        return [
            "case",
            [">=", ["get", "importance"], min_importance],
            size,
            0,
        ]

    step: list[Any] = ["step", ["zoom"], 0]
    if early is not None:
        step.extend((early[0], ["case", early[1], 11, 0]))
    step.extend((label_zoom, sized(11), later, sized(12)))
    return step


def _poi_label_later_zoom(label_zoom: int | str) -> int | str:
    """The zoom the POI names grow to 12 px: one zoom after a LATE label
    floor (≥ z17), z17 otherwise — a binding token (the template) names
    the binding that carries it."""
    if isinstance(label_zoom, str):
        # the template's token: ``{{layer.<band>_label_min_zoom}}`` ↔
        # ``{{layer.<band>_label_later_zoom}}``
        if not label_zoom.endswith("_min_zoom}}"):
            msg = f"unexpected label-zoom token {label_zoom!r}"
            raise ValueError(msg)
        return label_zoom.removesuffix("_min_zoom}}") + "_later_zoom}}"
    return max(17, label_zoom + 1)


#: Tile query of the accommodations geoplaces source — ONE for the
#: interactive overlay and its passive presence: identical tiles under
#: one URL, so toggling the overlay reuses what the presence already
#: fetched (two URLs kept two cache entries of the same viewport).
ACCOMMODATIONS_TILE_QUERY = (
    "?category_tree=accommodation"
    # flat color/parent/category_identifier props plus elevation
    # (popups) — the `category` object and `categories` array are
    # opt-in fields and stay off (they dominate tile size; nothing in
    # these documents reads them)
    "&fields=color,parent_color,parent_slug,"
    "category_identifier,importance,count,name,slug,"
    "elevation"
    "&max_label_zoom=11&cluster_max_zoom=7"
    "&cache_ttl_days=1"
)


def accommodations_style() -> dict[str, Any]:
    """The accommodations overlay style — the huts look on POI data.

    Same visual grammar as :data:`HUTS_STYLE` (mono SDF icons tinted by
    category color with the white halo ladder, Barlow Semi Condensed
    labels, selection circle, ``{{<slug>.icon_scale}}`` parameter),
    minus everything availability-specific (day strips, occupation
    disc — geoplaces carry no availability) and plus the server-side
    cluster rendering the function source provides:

    * z5–z7 (function's full-clustering zone, ``cluster_max_zoom=7``):
      category-colored cluster bubbles with member counts — one per
      (category, grid cell);
    * z8–z9 transition: high-importance places already raw (icons) while
      the rest still clusters;
    * z10+: raw icons + labels for every place (names from z14 —
      ``_OVERLAY_NAME_FIELD``, advisor 2026-12-27), icon ladder
      primitive → mono like the huts.
    """
    # One glyph at every zoom — the mono shape, SDF-tinted with the
    # category color; no primitive band (owner decision 2026-12-07).
    icon_ladder = [
        "coalesce",
        [
            "image",
            [
                "concat",
                "wd-sdf-accommodations:mono/amenity.",
                ["get", "category_identifier"],
            ],
        ],
        ["image", ACCOMMODATIONS_ICON_FALLBACK],
    ]

    # The plate, its icon twin and the individual icon: the twin is
    # DERIVED from the icon layer (:func:`_selected_icon_twin` — the same
    # ladder, so the two cannot drift apart) and sits right after its
    # plate, the document order the frontend expects.
    plate: dict[str, Any] = {
        # SELECTION PLATE (design review; see the amenity
        # overlay twin for the rationale) — white plate,
        # category ring when selected, neutral ring when hovered.
        "//#id": "Selection plate: white circle + category ring when selected, neutral dark ring when only hovered (opacity-gated on feature-state)",
        "id": "wd-accommodations-selected",
        "type": "circle",
        "source": ACCOMMODATIONS_SOURCE_ID,
        "source-layer": GEOPLACES_SOURCE,
        # the plate serves BOTH icon layers — a cluster or a raw place —
        # and nothing else (the two filters have no zoom gate to drop)
        "filter": [
            "any",
            deepcopy(_ACCOMMODATION_CLUSTER_FILTER),
            deepcopy(_ACCOMMODATION_COUNT_FILTER),
        ],
        "layout": {"visibility": "visible"},
        "paint": {
            "circle-blur": 0,
            "circle-color": "#ffffff",
            # selected-ONLY — hover has its own plate layer (:func:`_hover_plate`)
            "circle-opacity": _selected_opacity(),
            # stroke opacity MUST be gated separately — it
            # defaults to 1 and renders for EVERY feature
            # regardless of circle-opacity (the 2026-11-07
            # blue-ring storm: hundreds of thin rings covered
            # the map at city zooms).
            "circle-stroke-opacity": _selected_opacity(),
            "circle-stroke-color": [
                "case",
                ["to-boolean", ["feature-state", "color"]],
                ["feature-state", "color"],
                "#2673bf",
            ],
            "circle-stroke-width": _ring_width_ladder((7, 1.5, 16, 2.5)),
            "circle-radius": _plate_radius(_ACCOMMODATIONS_ICON_SIZE_STOPS),
        },
    }
    icon: dict[str, Any] = {
        "//#id": "Individual accommodations (unclustered): per-kind tinted icon with the white halo ladder, zoom-scaled by the icon_scale parameter",
        "id": "wd-accommodations",
        "type": "symbol",
        "source": ACCOMMODATIONS_SOURCE_ID,
        "source-layer": GEOPLACES_SOURCE,
        "minzoom": 5,
        "filter": _ACCOMMODATION_COUNT_FILTER,
        "layout": {
            # Icon + name in ONE symbol: a name that would collide is
            # dropped (text-optional), never the icon, and a name never
            # appears without its icon (the orphan labels of a separate
            # label layer — owner report 2026-12-24). The name is EMPTY
            # below z14 (advisor 2026-12-27): the overlay sits above the
            # village labels now, and one symbol's name would evict them
            # at z12–13 as surely as its icon — ``text-opacity: 0`` still
            # collides, an empty text-field places no box. The label
            # anchor policy is the shared one (:func:`_poi_text_layout`).
            **_poi_text_layout(
                _size_ladder(_AMENITY_TEXT_SIZE_STOPS),
                ["Barlow Semi Condensed SemiBold", "Noto Sans Bold"],
                offset=OVERLAY_LABEL_OFFSET,
            ),
            "text-field": _OVERLAY_NAME_FIELD,
            # COLLISION-AWARE since 2026-12-24 (owner: "it should not
            # collide — hide by importance"; supersedes the 2026-11-23
            # always-visible exemption): the icon yields to what was
            # placed before it and claims its box for what comes after.
            # sort-key ASCENDING → importance negated: the most important
            # places win.
            "symbol-sort-key": _poi_sort_key(),
            "icon-padding": _OVERLAY_ICON_PADDING,
            "icon-image": icon_ladder,
            "icon-size": _scaled_size_ladder(
                _ACCOMMODATIONS_ICON_SIZE_STOPS,
                ACCOMMODATIONS_ICON_SCALE_TOKEN,
            ),
            "visibility": "visible",
        },
        "paint": {
            # SDF runtime tinting: category color from the tiles,
            # white border around it (huts parity). Hover (paint
            # only — feature-state is illegal in layout props).
            "icon-color": ["coalesce", ["get", "color"], "#718096"],
            "icon-halo-color": _HALO_DEFAULT_COLOR,
            "icon-halo-width": _size_ladder(_AMENITY_HALO_STOPS),
            "icon-halo-blur": 0,
            "icon-opacity": [
                "interpolate",
                ["linear"],
                ["zoom"],
                5,
                0.7,
                10,
                0.8,
                13,
                0.9,
                16,
                1,
            ],
            "text-opacity": ["step", ["zoom"], 0, 11, 1],
            "text-color": "#224E3B",
            "text-halo-width": 1.2,
            "text-halo-color": "rgba(242, 247, 244, 0.9)",
        },
    }
    clusters: dict[str, Any] = {
        # Server-side clusters (count>1): the SAME per-kind icon as
        # individuals, just a little bigger with the member count (1.1×
        # at 2 → 1.4× at ≥ 8), no count text (owner 2026-12-27;
        # membership comes from GET /v1/geoplaces/near on click). The
        # decluttered country view until the raw icons graduate.
        "//#id": "Server-side clusters (count>1): same per-kind icon as individuals, just a little bigger with the member count, no count text - the decluttered country view until raw icons graduate",
        "id": "wd-accommodations-clusters",
        "type": "symbol",
        "source": ACCOMMODATIONS_SOURCE_ID,
        "source-layer": GEOPLACES_SOURCE,
        "minzoom": 5,
        "filter": _ACCOMMODATION_CLUSTER_FILTER,
        "layout": {
            "icon-image": icon_ladder,
            "icon-size": _cluster_icon_size(
                _AMENITY_ICON_SIZE_STOPS,
                multiplier=ACCOMMODATIONS_ICON_SCALE_TOKEN,
            ),
            # Clusters ALWAYS draw and NEVER claim space (owner
            # 2026-12-28, Meiringen z11.7: collision-aware clusters sat
            # under the village label — the family's stand-in was wiped
            # out at exactly the zooms where clusters are all there is;
            # the 2026-12-27 "collide like every other family" is
            # superseded). Both flags, unlike the old ``icon-overlap:
            # always`` alone, which claimed space and evicted labels.
            "icon-allow-overlap": True,
            "icon-ignore-placement": True,  # never evict basemap labels
            "icon-padding": 2,
            "symbol-sort-key": _cluster_sort_key(),
        },
        "paint": {
            "icon-color": ["coalesce", ["get", "color"], "#718096"],
            # Halo LADDER (absolute px, #478); white in every state
            # (hover = plate + neutral ring on the plate layer)
            "icon-halo-color": _HALO_DEFAULT_COLOR,
            "icon-halo-width": _size_ladder(_AMENITY_HALO_STOPS),
            "icon-halo-blur": 0,
            "icon-opacity": 0.85,
        },
    }
    layers: list[dict[str, Any]] = [
        # hover plate: below every icon layer, never raised (see
        # :func:`_hover_plate`) — where a cluster or a raw icon draws
        _overlay_hover_plate(plate, clusters=clusters, raw=icon),
        clusters,
        # plate, twin, icon
        plate,
        _selected_icon_twin(plate=plate, icon_layer=icon),
        icon,
    ]
    return {
        "version": 8,
        "name": "accommodations",
        "sources": {
            ACCOMMODATIONS_SOURCE_ID: {
                "type": "vector",
                # Inline tiles + MLT like wd-huts (serve-time MVT→MLT on
                # the explicit .mlt URL space; the tile-router strips the
                # suffix and forwards the query). minzoom 5 = the overlay
                # floor; maxzoom 14 — nothing new beyond (names arrive at
                # z11, symbols re-place from z14 ancestors on deeper
                # zooms, no further requests).
                "tiles": [
                    (
                        "{{env:MARTIN_TILE_URL}}/geoplaces/{z}/{x}/{y}.mlt"
                        + ACCOMMODATIONS_TILE_QUERY
                    )
                ],
                "encoding": "mlt",
                "minzoom": 5,
                "maxzoom": 14,
                "promoteId": "slug",
            },
        },
        "sprite": [
            {
                "id": ACCOMMODATIONS_SPRITE_ID,
                "url": "{{env:MARTIN_TILE_URL}}/sdf_sprite/accommodation",
            }
        ],
        "glyphs": GLYPHS,
        "layers": layers,
        "metadata": {
            "wd:slot_layers": [
                "wd-accommodations-hover",
                "wd-accommodations-clusters",
                "wd-accommodations-selected",
                "wd-accommodations-selected-icon",
                "wd-accommodations",
            ],
            **_selected_twins_metadata(layers),
        },
    }


def _accommodations_style_subset() -> dict[str, Any]:
    """Build the subset twin of the accommodations overlay (Leaflet).

    Same surgery classes as the huts twin (:func:`_huts_style_subset`):

    * **kept trimmed**: the cluster bubbles (zoom-only radius ladder —
      the count-scaled nested interpolate and the white stroke are
      outside subset v0.1) and the raw symbol — STATIC fallback sprite
      (``mono/amenity.accommodation.unknown``), runtime-tinted by the
      category color via ``case``/``has``/``get``, baked icon-size
      ladder (the ``icon_scale`` parameter rides on ``*``, not
      whitelisted). No text (the fallback draws labels client-side).
    * **dropped**: the cluster count labels (``to-string``), the
      feature-state selection circle.
    """
    return {
        "version": 8,
        "name": "accommodations",
        "sources": {
            ACCOMMODATIONS_SOURCE_ID: {
                key: value
                for key, value in accommodations_style()["sources"][
                    ACCOMMODATIONS_SOURCE_ID
                ].items()
                if key != "promoteId"
            }
        },
        # REGULAR pack (Leaflet renders sprite sheets as plain images;
        # SDF packs are distance fields — see the amenity subset twin)
        "sprite": [
            {
                "//#id": "Individual accommodations (unclustered): per-kind tinted icon with the white halo ladder, zoom-scaled by the icon_scale parameter",
                "id": "wd-accommodations",
                "url": "{{env:MARTIN_TILE_URL}}/sprite/accommodation",
            }
        ],
        "glyphs": GLYPHS,
        "layers": [
            {
                # Cluster icons (count-independent here — the subset
                # whitelist has no ``*`` to scale by count; ~1.35× the
                # raw size at every zoom).
                "//#id": "Server-side clusters (count>1): same per-kind icon as individuals, just a little bigger with the member count, no count text - the decluttered country view until raw icons graduate",
                "id": "wd-accommodations-clusters",
                "type": "symbol",
                "source": ACCOMMODATIONS_SOURCE_ID,
                "source-layer": GEOPLACES_SOURCE,
                "minzoom": 5,
                "filter": _ACCOMMODATION_CLUSTER_FILTER,
                "layout": {
                    "icon-image": ACCOMMODATIONS_ICON_FALLBACK_SUBSET,
                    "icon-size": _size_ladder(_AMENITY_CLUSTER_ICON_SIZE_STOPS),
                    "icon-allow-overlap": True,
                    "icon-ignore-placement": True,  # never evict basemap labels
                },
                "paint": {
                    "icon-color": [
                        "case",
                        ["has", "color"],
                        ["get", "color"],
                        "#718096",
                    ],
                    "icon-opacity": 0.85,
                },
            },
            {
                "//#id": "Individual accommodations (unclustered): per-kind tinted icon with the white halo ladder, zoom-scaled by the icon_scale parameter",
                "id": "wd-accommodations",
                "type": "symbol",
                "source": ACCOMMODATIONS_SOURCE_ID,
                "source-layer": GEOPLACES_SOURCE,
                "minzoom": 5,
                "filter": _ACCOMMODATION_COUNT_FILTER,
                "layout": {
                    "icon-image": ACCOMMODATIONS_ICON_FALLBACK_SUBSET,
                    # the individual ladder baked (same stops as the
                    # full profile's icon, no parameter token)
                    "icon-size": _size_ladder(_ACCOMMODATIONS_ICON_SIZE_STOPS),
                    "icon-allow-overlap": True,
                    "icon-ignore-placement": True,  # never evict basemap labels
                },
                "paint": {
                    "icon-color": [
                        "case",
                        ["has", "color"],
                        ["get", "color"],
                        "#718096",
                    ],
                    "icon-opacity": [
                        "interpolate",
                        ["linear"],
                        ["zoom"],
                        5,
                        0.7,
                        10,
                        0.8,
                        13,
                        0.9,
                        16,
                        1,
                    ],
                },
            },
        ],
        "metadata": {
            "wd:slot_layers": ["wd-accommodations-clusters", "wd-accommodations"]
        },
    }


#: Full accommodations overlay document (fallback palette baked at
#: import; tests import this — the seed re-uses the builder directly).
ACCOMMODATIONS_STYLE: dict[str, Any] = accommodations_style()

#: Subset twin — derived once at import so drift fails the seed gate
#: loudly (huts/transport pattern).
ACCOMMODATIONS_STYLE_SUBSET: dict[str, Any] = _accommodations_style_subset()


# ── Amenity overlay family (geoplaces per-subtree, importance bands) ─


#: Everything the generic builder needs per subtree. The bands were
#: IMPORTANCE-scaled (live staging counts/averages, verified 2026-11-03):
#: tier A (avg importance >= 50) — restaurant, health_and_emergency,
#: outdoor_services: ``min_zoom`` 5; tier B (~30–50) — groceries, shopping,
#: services, finance, tourism: ``min_zoom`` 9; tier C (< 30) — utilities,
#: automotive: ``min_zoom`` 13.
#:
#: WHEN the raw icons come (owner 2026-12-24: "presence POIs are too early
#: … only show when zoomed in"): the overlay's raw icons start ONE zoom
#: before the family's passive presence floor and ride the same importance
#: bands shifted one zoom earlier; below ``raw_min_zoom`` the server-side
#: clusters stand in (the tile URL clusters through ``raw_min_zoom`` − 1:
#: ``cluster_max_zoom = raw_min_zoom − 3`` with the default two-zoom
#: transition, ``importance_threshold`` 101 so nothing graduates raw inside
#: it — and the raw layer never meets the clustered path's anonymous
#: single-place clusters, whose ``slug`` is ``''`` and would light up the
#: selected-icon twins). The gate separates KINDS (a hospital at 75 from a doctor at 48; a
#: restaurant from a fast-food counter at ≤ 45), never places inside one
#: kind — importance is quantized per kind; within-kind density is
#: collision + sort order.
#:
#: Sprites: every subtree collection serves an SDF pack at
#: ``/sdf_sprite/<subtree>`` (martin_sync generates them from DB
#: categories; verified on staging 2026-11-03) with
#: ``<color|mono|primitive>/amenity.<subtree>[.<leaf>]`` icons — sparse
#: per-leaf coverage coalesces to the subtree ROOT icon
#: (``mono/amenity.<subtree>``), the generic per-subtree fallback.
#: Dedicated iconpacks (accommodation-grade) are a later pass.
#:
#: ``icon`` = frontend overlay-chip icon id (static
#: ``overlays/exports/<name>.svg``) — provisional stand-ins, swap when
#: dedicated chips land (accommodations precedent: "huts").
@dataclass(frozen=True)
class AmenityOverlaySpec:
    subtree: str
    name: str
    description: str
    min_zoom: int
    #: server-side clustering ceiling of the tile URL (clusters through
    #: ``raw_min_zoom`` − 1, everything raw from ``raw_min_zoom``)
    cluster_max_zoom: int
    max_label_zoom: int
    order: int
    #: first zoom of the raw (unclustered) icons
    raw_min_zoom: int
    #: (zoom, minimum importance) stops of the raw icons' zoom ×
    #: importance gate — the LAST stop is 0 (everything raw)
    gate: tuple[tuple[int, int], ...]
    #: the SUBSET twin's raw floor (it cannot gate by importance: its raw
    #: layer only ever sees what the tiles no longer cluster)
    subset_raw_min_zoom: int = 0

    @property
    def graduation(self) -> int:
        """The importance from which a place is a RAW feature inside the
        transition zone (``importance_threshold`` of the full profile's
        tile URL) — the gate's first stop, so a graduated place is never
        gated out and nothing vanishes between cluster and icon."""
        return self.gate[0][1]


AMENITY_OVERLAYS: dict[str, AmenityOverlaySpec] = {
    # ── tier A: accommodation parity ──
    "restaurant": AmenityOverlaySpec(
        subtree="restaurant",
        name="Restaurants",
        description=(
            "Restaurants, cafés and bars from the POI database "
            "(geoplaces vector tiles, server-clustered, MLT via Martin)."
        ),
        min_zoom=5,
        cluster_max_zoom=11,
        max_label_zoom=11,
        order=12,
        raw_min_zoom=14,
        gate=((14, 60), (15, 48), (16, 0)),
    ),
    "health_and_emergency": AmenityOverlaySpec(
        subtree="health_and_emergency",
        name="Health & emergency",
        description=(
            "Doctors, pharmacies and emergency services from the POI "
            "database (geoplaces vector tiles, server-clustered, MLT "
            "via Martin)."
        ),
        min_zoom=5,
        cluster_max_zoom=9,
        max_label_zoom=11,
        order=13,
        raw_min_zoom=12,
        gate=((12, 65), (14, 60), (15, 45), (16, 0)),
    ),
    "outdoor_services": AmenityOverlaySpec(
        subtree="outdoor_services",
        name="Outdoor services",
        description=(
            "Bike rental and repair, showers and other outdoor services "
            "from the POI database (geoplaces vector tiles, "
            "server-clustered, MLT via Martin)."
        ),
        min_zoom=5,
        cluster_max_zoom=10,
        max_label_zoom=11,
        order=14,
        raw_min_zoom=13,
        gate=((13, 75), (14, 70), (15, 0)),
    ),
    # ── tier B: mid importance ──
    "groceries": AmenityOverlaySpec(
        subtree="groceries",
        name="Groceries",
        description=(
            "Supermarkets, bakeries and other food shops from the POI "
            "database (geoplaces vector tiles, server-clustered, MLT "
            "via Martin)."
        ),
        min_zoom=9,
        cluster_max_zoom=11,
        max_label_zoom=11,
        order=15,
        raw_min_zoom=14,
        gate=((14, 60), (15, 0)),
    ),
    "shopping": AmenityOverlaySpec(
        subtree="shopping",
        name="Shopping",
        description=(
            "Shops and retail from the POI database (geoplaces vector "
            "tiles, server-clustered, MLT via Martin)."
        ),
        min_zoom=9,
        cluster_max_zoom=11,
        max_label_zoom=11,
        order=16,
        raw_min_zoom=14,
        gate=((14, 60), (15, 0)),
    ),
    "tourism": AmenityOverlaySpec(
        subtree="tourism",
        name="Tourism",
        description=(
            "Attractions, museums and viewpoints from the POI database "
            "(geoplaces vector tiles, server-clustered, MLT via Martin)."
        ),
        min_zoom=9,
        cluster_max_zoom=10,
        max_label_zoom=11,
        order=17,
        raw_min_zoom=13,
        gate=((13, 70), (14, 55), (15, 0)),
    ),
    "services": AmenityOverlaySpec(
        subtree="services",
        name="Services",
        description=(
            "Hairdressers, repairs and other everyday services from the "
            "POI database (geoplaces vector tiles, server-clustered, "
            "MLT via Martin)."
        ),
        min_zoom=9,
        cluster_max_zoom=11,
        max_label_zoom=11,
        order=18,
        raw_min_zoom=14,
        gate=((14, 60), (15, 0)),
    ),
    "finance": AmenityOverlaySpec(
        subtree="finance",
        name="Finance",
        description=(
            "Banks and ATMs from the POI database (geoplaces vector "
            "tiles, server-clustered, MLT via Martin)."
        ),
        min_zoom=9,
        cluster_max_zoom=11,
        max_label_zoom=11,
        order=19,
        raw_min_zoom=14,
        gate=((14, 60), (15, 0)),
    ),
    # ── tier C: low importance, close-up only ──
    "utilities": AmenityOverlaySpec(
        subtree="utilities",
        name="Utilities",
        description=(
            "Toilets, drinking water and fire pits from the POI database "
            "(geoplaces vector tiles, visible when zoomed in close, MLT "
            "via Martin)."
        ),
        min_zoom=13,
        cluster_max_zoom=11,
        max_label_zoom=13,
        order=20,
        raw_min_zoom=14,
        gate=((14, 60), (15, 0)),
    ),
    "automotive": AmenityOverlaySpec(
        subtree="automotive",
        name="Automotive",
        description=(
            "Parking, fuel and charging from the POI database (geoplaces "
            "vector tiles, visible when zoomed in close, MLT via "
            "Martin)."
        ),
        min_zoom=13,
        cluster_max_zoom=11,
        max_label_zoom=13,
        order=21,
        raw_min_zoom=14,
        gate=((14, 60), (15, 0)),
    ),
}


#: How fast the gate's importance bar falls per zoom level while the
#: raw icons graduate out of the clusters (and the lowest it falls to
#: before the family's own ladder takes over).
GATE_DESCENT_PER_ZOOM = 10
GATE_DESCENT_FLOOR = 45


def _graduating_gate(
    first: int, gate: tuple[tuple[int, int], ...]
) -> tuple[tuple[int, int], ...]:
    """The gate from the transition zone's first zoom: the graduation
    threshold at ``first``, then a bar that falls ten points per zoom
    (never below :data:`GATE_DESCENT_FLOOR`) until the family's own
    ladder starts, which then only ever lowers it further — the stops
    form a non-increasing step function, so the number of icons per
    screen never drops when zooming in (advisor 2026-12-24, groceries
    z12 → z13: "FEWER icons than z12"; the tiles are practically
    unclustered from z13, so a flat bar until the old ladder started
    hid four out of five places)."""
    stops: list[tuple[int, int]] = []
    bar = gate[0][1]
    zoom = first
    while zoom < gate[0][0]:
        stops.append((zoom, bar))
        zoom += 1
        bar = max(bar - GATE_DESCENT_PER_ZOOM, GATE_DESCENT_FLOOR)
    for zoom, threshold in gate:
        bar = min(bar, threshold)
        if not stops or stops[-1][1] != bar:
            stops.append((zoom, bar))
    return tuple(stops)


def _raw_from_the_transition(spec: AmenityOverlaySpec) -> AmenityOverlaySpec:
    """Raw icons from the transition zone's start (owner 2026-12-24,
    groceries at z13: "shows very little — and more when zooming out"):
    the tile URL's ``importance_threshold`` is the gate's first threshold
    (``spec.graduation``), so the notable places leave the clusters as
    raw icons from ``cluster_max_zoom + 1`` while the rest stays
    clustered; the bar then falls zoom by zoom (:func:`_graduating_gate`)
    so the density only ever grows with the zoom. The raw layer never
    starts below the overlay's own floor."""
    first = max(spec.cluster_max_zoom + 1, spec.min_zoom)
    return replace(
        spec,
        raw_min_zoom=first,
        gate=_graduating_gate(first, spec.gate),
        subset_raw_min_zoom=spec.raw_min_zoom,
    )


AMENITY_OVERLAYS = {
    group: _raw_from_the_transition(spec) for group, spec in AMENITY_OVERLAYS.items()
}

# ── Shared style templates (openspec map-style-templates, D3–D6/D10) ──
#
# The ten POI overlays no longer carry twenty inline documents from a
# per-group builder: ONE template per profile — ``poi-overlay`` full and
# subset — holds the layer grammar with ``{{layer.<key>}}`` binding
# tokens, and each layer row carries its group's values
# (``MapLayer.style_bindings``, validated against the template's
# ``bindings_schema``). Binding runs server-side (``basemaps.binding``):
# the seed, the CI dump and the parity test bind the same code-side
# documents defined here. The bound documents equal the pre-conversion
# inline documents (``fixtures/style_parity/``) — subset exactly, full
# modulo the ``{{poi.icon_scale}}`` multiplier on the three icon-size
# ladders (the one user-facing knob, design D3).

#: Template slugs (``MapStyleTemplate.slug``; one row per profile).
POI_OVERLAY_TEMPLATE = "poi-overlay"
POI_PRESENCE_TEMPLATE = "poi-presence"

#: The user-facing icon-size knob of the full POI overlays — one
#: ``MapParameter`` (number 0.5–2, step 0.1, default 1, the
#: ``huts.icon_scale`` shape) linked by the ten full rows; the multiplier
#: on every stop of the three icon ladders. The subset twins link
#: nothing: the whitelist has no ``*``, and a ``case`` between ladders is
#: rejected by the validator (their ladders are baked).
POI_ICON_SCALE_PARAM = "poi.icon_scale"
POI_ICON_SCALE_TOKEN = "{{poi.icon_scale}}"

#: Tile URL of the POI overlays and their passive presence — ONE template
#: for both, so toggling an overlay reuses the tiles the presence already
#: fetched (same URL = same cache entry). The tile URL carries the group
#: and its band; ``tile_extra_params`` (default empty) appends the
#: importance gate's tile-parameter hook (design D6 A′), and
#: ``tile_extra_fields`` (default empty) appends opt-in tile properties to
#: the ``fields`` list — today the isolation of openspec
#: ``poi-density-rank`` (``tile_extra_fields_problem`` validates it).
POI_TILE_URL_TEMPLATE: str = (
    "{{env:MARTIN_TILE_URL}}/geoplaces/{z}/{x}/{y}.mlt"
    "?category_tree={{layer.category_tree}}"
    "&fields=color,parent_color,parent_slug,"
    "category_identifier,importance,count,name,slug,"
    "elevation{{layer.tile_extra_fields}}"
    "&max_label_zoom={{layer.max_label_zoom}}"
    "&cluster_max_zoom={{layer.cluster_max_zoom}}"
    "&cache_ttl_days=1"
    "{{layer.tile_extra_params}}"
)

#: Cluster parameters the frontend forwards on cluster clicks
#: (``FORWARDABLE_CLUSTER_PARAMS``, ``src/selection/cluster-behavior.ts``).
#: The geoplaces tile function reads more (``cluster_low_zoom_offset``),
#: but a ``tile_extra_params`` binding may only name these: a clicked
#: cluster's members are fetched by ``GET /v1/geoplaces/near`` with
#: exactly the forwarded set, so a value the frontend does not forward
#: desyncs the click from the tiles (openspec ``geoplaces-near``). The
#: seed fails on any other parameter (design D6, risk "A′ desyncs
#: cluster clicks").
FORWARDABLE_CLUSTER_PARAMS: frozenset[str] = frozenset(
    {"importance_threshold", "cluster_max_zoom", "cluster_radius_m", "cluster_ref_zoom"}
)

#: The forwarded parameters the tile function casts to a FLOAT
#: (``cluster_radius_m float`` in ``get_geoplaces_for_tiles``); every other
#: forwarded one is an INTEGER (``importance_threshold``,
#: ``cluster_max_zoom``, ``cluster_ref_zoom`` — ``int``). A value that does
#: not parse fails the cast, and with it every tile of the overlay that
#: carries it (review round 3, S5).
FLOAT_CLUSTER_PARAMS: frozenset[str] = frozenset({"cluster_radius_m"})

#: PostgreSQL ``int4`` — what the tile function's ``::int`` casts accept.
#: A value outside it overflows the cast (``importance_threshold=
#: 99999999999`` used to pass every gate) and fails every tile of the
#: overlay that carries it.
INT4_MIN: int = -(2**31)
INT4_MAX: int = 2**31 - 1

#: The forwarded parameters that are ZOOMS, and the zoom range each one
#: takes: ``cluster_max_zoom`` the range of its own binding's schema,
#: ``cluster_ref_zoom`` (the radius formula's reference zoom) that of a
#: tile zoom. Inside int4 these still broke the clustered tiles — the
#: grid size is ``cluster_radius_m * power(2.0, cluster_ref_zoom - z)``
#: (``power`` overflows on an exponent in the billions), and the exponent
#: is an int4 difference (out of range at the lower edge).
ZOOM_CLUSTER_PARAMS: dict[str, tuple[int, int]] = {
    "cluster_max_zoom": (0, 18),
    "cluster_ref_zoom": (0, 24),
}

#: ``cluster_radius_m`` is a length on Earth (metres at the reference
#: zoom, the grid size scales with ``2^(ref zoom - z)``): a radius beyond
#: the planet's circumference (~40,000 km) is never a cluster radius. The
#: ``::float`` cast accepts far more — and ``NaN``/``Infinity``.
CLUSTER_RADIUS_M_MAX: float = 40_000_000.0

#: Query-parameter names :data:`POI_TILE_URL_TEMPLATE` already carries —
#: PARSED from it, never matched as a substring (review round 3, nit 1):
#: ``name in POI_TILE_URL_TEMPLATE`` also matched a name that is part of
#: another (``zoom`` inside ``cluster_max_zoom``) and read the trailing
#: ``{{layer.tile_extra_params}}`` token — the VALUE of ``cache_ttl_days``
#: — as if it were a parameter of its own. A ``tile_extra_params`` value
#: may not set any of them a second time.
POI_TILE_URL_TEMPLATE_PARAMS: frozenset[str] = frozenset(
    name for name, _raw in parse_qsl(POI_TILE_URL_TEMPLATE.partition("?")[2])
)

#: What the tile function's ``::int`` / ``::float`` casts accept, in URL
#: syntax: an optionally signed decimal, a float with an optional
#: fraction and exponent (no whitespace, no ``_`` separators — Postgres
#: would reject those where Python's ``int()``/``float()`` accept them).
_INTEGER_PARAM_RE: re.Pattern[str] = re.compile(r"[+-]?\d+")
_FLOAT_PARAM_RE: re.Pattern[str] = re.compile(r"[+-]?(\d+\.?\d*|\.\d+)([eE][+-]?\d+)?")

#: The raw-icon layer's filter today: raw places only (server-side
#: clusters carry ``count > 1``). The schema default of ``raw_filter``.
POI_RAW_COUNT_FILTER: list[Any] = ["==", ["get", "count"], 1]

#: The documented importance gate (design D6 A, spec "Optional importance
#: gate"): importance ≥ 65 until z11, ≥ 50 until z13, ≥ 30 until z14,
#: nothing from z14 on (the last ``step`` output is 0 — a choice: the
#: filter's zoom is the floored view zoom, so later stops remain
#: possible). Pinned by
#: ``fixtures/styles/poi-overlay-gated-sample--medium--full.json``.
POI_IMPORTANCE_GATE_FILTER: list[Any] = [
    "all",
    ["==", ["get", "count"], 1],
    [
        ">=",
        ["get", "importance"],
        ["step", ["zoom"], 65, 11, 50, 13, 30, 14, 0],
    ],
]


def _cluster_param_value_problem(name: str, raw: str) -> str | None:
    """Why ``name=raw`` cannot reach the tile function (``None`` = it can):
    the value must be what the function casts it to — an integer for
    every forwarded parameter but ``cluster_radius_m`` (a float) — and
    inside the range the function survives: int4 for the integers, a
    zoom for the zooms (:data:`ZOOM_CLUSTER_PARAMS`), a finite length on
    Earth for the radius (:data:`CLUSTER_RADIUS_M_MAX`)."""
    is_float = name in FLOAT_CLUSTER_PARAMS
    pattern = _FLOAT_PARAM_RE if is_float else _INTEGER_PARAM_RE
    if pattern.fullmatch(raw) is None:
        return (
            f"{name}={raw!r} is not {'a number' if is_float else 'an integer'} — the "
            f"tile function casts {name} to {'a float' if is_float else 'an integer'} "
            "and fails every tile of the overlay on a value it cannot cast"
        )
    if is_float:
        # NaN fails every comparison, so the range rejects it too
        radius = float(raw)
        if not 0 <= radius <= CLUSTER_RADIUS_M_MAX:
            return (
                f"{name}={raw!r} is outside 0–{CLUSTER_RADIUS_M_MAX:,.0f} — a cluster "
                "radius is a finite length on Earth, in metres"
            )
        return None
    value = int(raw)
    zoom_range = ZOOM_CLUSTER_PARAMS.get(name)
    if zoom_range is not None:
        if not zoom_range[0] <= value <= zoom_range[1]:
            return (
                f"{name}={raw!r} is outside the zoom range {zoom_range[0]}–"
                f"{zoom_range[1]} — {name} is a zoom, and the tile function's "
                "grid formula overflows on any other value"
            )
        return None
    if not INT4_MIN <= value <= INT4_MAX:
        return (
            f"{name}={raw!r} is outside the PostgreSQL integer range "
            f"{INT4_MIN}–{INT4_MAX} — the tile function casts {name} ::int and "
            "fails every tile of the overlay on an overflow"
        )
    return None


def tile_extra_params_problem(value: object) -> str | None:
    """Why a ``tile_extra_params`` binding cannot be used (``None`` = it can).

    The value is appended verbatim to the tile URL after
    ``cache_ttl_days=1``: it must be empty or an ``&``-prefixed query
    suffix (``&importance_threshold=65``) whose every parameter

    * is one the frontend forwards on cluster clicks
      (:data:`FORWARDABLE_CLUSTER_PARAMS`) — or the ONE non-cluster
      parameter, ``isolation_floor`` (:data:`POI_ISOLATION_FLOOR_PARAM`,
      openspec ``poi-density-rank``: the family's kind floor for the tile
      function's isolation stage, an integer 0–100; it shapes no cluster —
      the membership helper never reads it, the frontend fetches tile URLs
      as they are served and the near endpoint needs none of it),
    * is not one the tile URL template already carries
      (:data:`POI_TILE_URL_TEMPLATE_PARAMS`, parsed — ``cluster_max_zoom``
      has its own binding; a second occurrence would be ambiguous),
    * is set at most once (a repeated parameter is ambiguous too), and
    * has a value the tile function can cast AND compute with: an
      integer inside PostgreSQL's int4 range, except ``cluster_radius_m``
      (a finite float inside :data:`CLUSTER_RADIUS_M_MAX`) —
      ``get_geoplaces_for_tiles`` casts ``importance_threshold``,
      ``cluster_max_zoom`` and ``cluster_ref_zoom`` ``::int`` and
      computes the grid from the two zooms, and a value that overflows
      either fails every tile of the overlay (review round 3, S5; the
      binding type ``integer`` guards the bindings themselves, this
      guards the URL suffix — the zooms additionally inside
      :data:`ZOOM_CLUSTER_PARAMS`). ``isolation_floor`` takes an integer
      inside :data:`POI_ISOLATION_FLOOR_MIN`–:data:`POI_ISOLATION_FLOOR_MAX`:
      the tile function runs the stage for such a value only, anything
      else would leave a density-gated style reading a property the tiles
      never carry.

    The returned message names the offending parameter; ``MapLayer.clean()``,
    ``MapStyleTemplate.clean()`` (the schema default) and the seed gate
    turn it into a rejection.
    """
    if not isinstance(value, str):
        return f"must be a string, got {type(value).__name__}"
    if not value:
        return None
    if not value.startswith("&"):
        return f"{value!r} must start with '&' (it is appended to the URL query)"
    seen: set[str] = set()
    for part in value[1:].split("&"):
        name, sep, raw = part.partition("=")
        if not sep or not name or not raw:
            return f"{part!r} is not a &name=value parameter"
        if name == POI_ISOLATION_FLOOR_PARAM:
            problem: str | None = _isolation_floor_value_problem(raw)
        elif name not in FORWARDABLE_CLUSTER_PARAMS:
            return (
                f"{name!r} is not a cluster parameter the frontend forwards "
                "on cluster clicks (allowed: "
                f"{', '.join(sorted(FORWARDABLE_CLUSTER_PARAMS))}, plus the "
                f"non-cluster {POI_ISOLATION_FLOOR_PARAM})"
            )
        else:
            problem = None
        if name in POI_TILE_URL_TEMPLATE_PARAMS:
            return (
                f"{name!r} is already carried by the tile URL template — set it "
                "through its own binding"
            )
        if name in seen:
            return (
                f"{name!r} is set more than once — a repeated parameter is "
                "ambiguous in the URL"
            )
        seen.add(name)
        if problem is not None:
            return problem
        if name != POI_ISOLATION_FLOOR_PARAM:
            problem = _cluster_param_value_problem(name, raw)
            if problem is not None:
                return problem
    return None


def _isolation_floor_value_problem(raw: str) -> str | None:
    """Why ``isolation_floor=raw`` cannot reach the isolation stage
    (``None`` = it can): the tile function runs the stage for an integer
    0–100 only (``geometries.0079``) and silently ignores any other value
    — a density-gated style would then read a property the tiles never
    carry."""
    if _INTEGER_PARAM_RE.fullmatch(raw) is None:
        return (
            f"{POI_ISOLATION_FLOOR_PARAM}={raw!r} is not an integer — the tile "
            "function's isolation stage takes a whole-number importance floor"
        )
    value = int(raw)
    if not POI_ISOLATION_FLOOR_MIN <= value <= POI_ISOLATION_FLOOR_MAX:
        return (
            f"{POI_ISOLATION_FLOOR_PARAM}={raw!r} is outside "
            f"{POI_ISOLATION_FLOOR_MIN}–{POI_ISOLATION_FLOOR_MAX} — it is an "
            "importance floor; the tile function's isolation stage does not run "
            "on any other value"
        )
    return None


#: A ``{{…}}`` binding token of a template value.
_BINDING_TOKEN_RE: re.Pattern[str] = re.compile(r"\{\{[^}]*\}\}")

#: Opt-in tile properties a ``tile_extra_fields`` binding may append to the
#: ``fields`` list — today the isolation of openspec ``poi-density-rank``.
TILE_EXTRA_FIELDS_ALLOWLIST: frozenset[str] = frozenset({POI_ISOLATION_FIELD})


def tile_extra_fields_problem(value: object, template_fields: str) -> str | None:
    """Why a ``tile_extra_fields`` binding cannot be used (``None`` = it can).

    The value is appended verbatim to the tile URL's ``fields`` list (after
    the template's own list, ``template_fields``): it must be empty or a
    comma-prefixed list (``,isolation_m``) whose every token

    * is an opt-in property the tile function knows
      (:data:`TILE_EXTRA_FIELDS_ALLOWLIST`),
    * is set at most once, and
    * is not one the template's list already carries (``template_fields``
      is PARSED, never matched as a substring: a token that is part of
      another would slip through).

    The field without a reader is accepted (harmless); a reader without
    the field is :func:`density_problems`' rejection.
    """
    if not isinstance(value, str):
        return f"must be a string, got {type(value).__name__}"
    if not value:
        return None
    if not value.startswith(","):
        return (
            f"{value!r} must start with ',' (it is appended to the tile URL's "
            "fields list)"
        )
    carried = {token.strip() for token in template_fields.split(",") if token.strip()}
    seen: set[str] = set()
    for token in value[1:].split(","):
        if not token or token != token.strip():
            return f"{token!r} is not a bare field name (no whitespace, no empty token)"
        if token in carried:
            return f"{token!r} is already carried by the template's fields list"
        if token not in TILE_EXTRA_FIELDS_ALLOWLIST:
            return (
                f"{token!r} is not an opt-in tile property (allowed: "
                f"{', '.join(sorted(TILE_EXTRA_FIELDS_ALLOWLIST))})"
            )
        if token in seen:
            return f"{token!r} is set more than once — a repeated field is ambiguous"
        seen.add(token)
    return None


def template_fields(url_template: str) -> str:
    """The ``fields`` value of a tile URL template (``''`` when absent),
    its binding tokens (``{{layer.tile_extra_fields}}``) removed."""
    for name, raw in parse_qsl(url_template.partition("?")[2]):
        if name == "fields":
            return _BINDING_TOKEN_RE.sub("", raw)
    return ""


def _poi_ladder(stops: list[tuple[int, float]], scaled: bool = False) -> list[Any]:
    """Zoom ladder with (``scaled``) the icon-scale multiplier on every
    stop value — ``["*", v, "{{poi.icon_scale}}"]``, the accommodations
    shape (``_cluster_icon_size`` adds the count scale for clusters)."""
    if not scaled:
        return _size_ladder(stops)
    flat: list[Any] = []
    for zoom, size in stops:
        flat.extend((zoom, ["*", size, POI_ICON_SCALE_TOKEN]))
    return ["interpolate", ["linear"], ["zoom"], *flat]


def _poi_icon_ladder() -> list[Any]:
    """One glyph at every zoom — the mono shape, SDF-tinted with the kind's
    color, coalescing to the group ROOT icon when a leaf icon is missing
    (``icon_root`` is the sprite id every icon name starts with)."""
    return [
        "coalesce",
        [
            "image",
            [
                "concat",
                "{{layer.icon_root}}:mono/amenity.",
                ["get", "category_identifier"],
            ],
        ],
        ["image", "{{layer.icon_root}}:mono/amenity.{{layer.slug}}"],
    ]


def poi_overlay_template() -> dict[str, Any]:
    """``poi-overlay`` [full] — the geoplaces overlay grammar.

    The accommodations overlay's visual grammar (see
    :func:`accommodations_style`) with every per-group fact as a
    ``{{layer.<key>}}`` binding: source ``wd-<slug>``, sprite id
    ``icon_root`` (``wd-sdf-<group>``) → ``/sdf_sprite/<collection>``,
    the tile URL's ``category_tree`` / band zooms / optional extra
    params, the floors from the row's ``min_zoom``. Design D10 keeps this
    document as its excerpt. Two admin-only hooks are shipped disabled
    (design D6): ``tile_extra_params`` (default empty) and the raw
    layer's ``raw_filter`` (default the count filter); the collision
    exemption ``icon-overlap`` / ``icon-ignore-placement`` on the RAW
    layer is optional structure — a ``null`` binding removes the
    property (today's documents carry none). The cluster layer always
    draws and never claims space (owner 2026-12-28), unbindable. The
    icon-size ladders carry
    the user-facing ``{{poi.icon_scale}}`` multiplier on every stop.
    """
    source_id = "wd-{{layer.slug}}"
    cluster_filter: list[Any] = [">", ["get", "count"], 1]
    scaled_clusters = _cluster_icon_size(
        _AMENITY_ICON_SIZE_STOPS, multiplier=POI_ICON_SCALE_TOKEN
    )
    # The plate, its icon twin and the raw icon layer: the twin is
    # DERIVED from the icon layer (:func:`_selected_icon_twin` — the
    # same ladder, so the two cannot drift apart) and sits right after
    # its plate, the document order the frontend expects.
    plate: dict[str, Any] = {
        # SELECTION PLATE (design review): solid white plate with a
        # category-color ring — the Leaflet active-shield
        # equivalent. Doubles as the hover affordance: the same plate
        # with a NEUTRAL dark ring (the frontend drives hover/selected
        # feature states).
        # Circles never collide, so the plate can sit above the
        # symbol layers and lift the marker visually.
        "id": f"{source_id}-selected",
        "type": "circle",
        "source": source_id,
        "source-layer": GEOPLACES_SOURCE,
        # the plate serves BOTH icon layers — a cluster or a raw place —
        # and nothing else: its raw branch is the raw layer's filter
        # WITHOUT the zoom gate (a selected place rings at any zoom)
        "filter": [
            "any",
            deepcopy(cluster_filter),
            "{{layer.raw_plate_filter}}",
        ],
        "layout": {"visibility": "visible"},
        "paint": {
            "circle-blur": 0,
            "circle-color": "#ffffff",
            # selected-ONLY — hover has its own plate layer (:func:`_hover_plate`)
            "circle-opacity": _selected_opacity(),
            # stroke opacity MUST be gated separately — it defaults
            # to 1 and renders for EVERY feature regardless of
            # circle-opacity (the 2026-11-07 blue-ring storm).
            "circle-stroke-opacity": _selected_opacity(),
            "circle-stroke-color": [
                "case",
                ["to-boolean", ["feature-state", "color"]],
                ["feature-state", "color"],
                "#2673bf",
            ],
            "circle-stroke-width": _ring_width_ladder((7, 1.5, 16, 2.5)),
            # hugging the icon ladder: half the drawn glyph + 3 px, ×
            # count scale so selected clusters plate correctly
            # (count=1 → 1.0)
            "circle-radius": _plate_radius(_AMENITY_ICON_SIZE_STOPS),
        },
    }
    raw: dict[str, Any] = {
        "id": source_id,
        "type": "symbol",
        "source": source_id,
        "source-layer": GEOPLACES_SOURCE,
        # The raw icons' own floor (``raw_min_zoom``): one zoom before
        # the family's passive presence; clusters stand in below it.
        "minzoom": "{{layer.raw_min_zoom}}",
        # The raw-icon layer's filter — the zoom × importance gate
        # binds here (default: the plain count filter, see
        # POI_RAW_COUNT_FILTER).
        "filter": "{{layer.raw_filter}}",
        "layout": {
            # Icon + name in ONE symbol: a colliding name is dropped
            # (text-optional), never the icon, and a name never appears
            # without its icon. The name is EMPTY below z14 (advisor
            # 2026-12-27: the overlay sits above the village labels — one
            # symbol's name would evict them as surely as its icon; an
            # empty text-field places no box, ``text-opacity: 0`` still
            # would). The label anchor policy is the shared one
            # (:func:`_poi_text_layout`).
            **_poi_text_layout(
                _size_ladder(_AMENITY_TEXT_SIZE_STOPS),
                ["Barlow Semi Condensed SemiBold", "Noto Sans Bold"],
                offset=OVERLAY_LABEL_OFFSET,
            ),
            "text-field": _OVERLAY_NAME_FIELD,
            # NO allow-overlap: collision-aware decluttering; sort-key
            # ASCENDING → the most important (named) places win
            "symbol-sort-key": "{{layer.sort_key}}",
            "icon-padding": _OVERLAY_ICON_PADDING,
            "icon-image": _poi_icon_ladder(),
            "icon-size": _poi_ladder(_AMENITY_ICON_SIZE_STOPS, scaled=True),
            "visibility": "visible",
            # Optional collision exemption (null removes the
            # property)
            "icon-overlap": "{{layer.icon_overlap}}",
            "icon-ignore-placement": "{{layer.icon_ignore_placement}}",
        },
        "paint": {
            # SDF runtime tinting: category color from the tiles, white
            # border around it (huts parity). Hover (paint props only
            # — feature-state is illegal in layout): full opacity +
            # halo +1px.
            "icon-color": ["coalesce", ["get", "color"], "#718096"],
            "icon-halo-color": _HALO_DEFAULT_COLOR,
            "icon-halo-width": _size_ladder(_AMENITY_HALO_STOPS),
            "icon-halo-blur": 0,
            "icon-opacity": [
                "interpolate",
                ["linear"],
                ["zoom"],
                5,
                0.7,
                10,
                0.8,
                13,
                0.9,
                16,
                1,
            ],
            "text-opacity": [
                "step",
                ["zoom"],
                0,
                "{{layer.max_label_zoom}}",
                1,
            ],
            "text-color": "#224E3B",
            "text-halo-width": 1.2,
            "text-halo-color": "rgba(242, 247, 244, 0.9)",
        },
    }
    clusters: dict[str, Any] = {
        # Server-side clusters (count>1): the SAME per-kind icon as
        # individuals, just a little bigger with the member count (1.1×
        # at 2 → 1.4× at ≥ 8), no count text (owner 2026-12-27;
        # membership comes from GET /v1/geoplaces/near on click) until
        # the raw icons graduate at cmz+2 (+1 for the z10+ style flip).
        "id": f"{source_id}-clusters",
        "type": "symbol",
        "source": source_id,
        "source-layer": GEOPLACES_SOURCE,
        "minzoom": "{{layer.min_zoom}}",
        "filter": cluster_filter,
        "layout": {
            "icon-image": _poi_icon_ladder(),
            "icon-size": scaled_clusters,
            # Clusters ALWAYS draw and NEVER claim space (owner
            # 2026-12-28: collision-aware clusters were culled by the
            # village labels they sit under — a cluster sits on its most
            # important member, in the village centre). One icon per
            # cell, a few per screen, in the overlay slot below the
            # keepers: village, city and peak text overprints them and
            # they evict nothing. Several kinds may share a cell and
            # stack — accepted. The sort key orders the stack (the
            # cluster on the more important members on top).
            "icon-allow-overlap": True,
            "icon-ignore-placement": True,  # never evict basemap labels
            "symbol-sort-key": _cluster_sort_key(),
            "icon-padding": 2,
        },
        "paint": {
            "icon-color": ["coalesce", ["get", "color"], "#718096"],
            # HALO LADDER, not a constant: halo width is ABSOLUTE
            # pixels and does NOT scale with icon-size (#478) — a
            # constant on the small low-zoom cluster icons rendered
            # as a solid white plate behind the glyph.
            "icon-halo-width": _size_ladder(_AMENITY_HALO_STOPS),
            "icon-halo-blur": 0,
            # white halo in every state (hover = plate + neutral ring)
            "icon-halo-color": _HALO_DEFAULT_COLOR,
            "icon-opacity": 0.85,
        },
    }
    layers: list[dict[str, Any]] = [
        # hover plate: below every icon layer, never raised (see
        # :func:`_hover_plate`) — where a cluster or a gated raw icon
        # draws (the raw branch carries the raw floor and filter tokens)
        _overlay_hover_plate(plate, clusters=clusters, raw=raw),
        clusters,
        # plate, twin, icon
        plate,
        _selected_icon_twin(
            plate=plate,
            icon_layer=raw,
            # the CLUSTER ladder, as this twin has carried it since its
            # first release: at count 1 the count scale is the identity,
            # so it IS the raw layer's ladder for the one place the filter
            # names (pinned by the parity fixtures and
            # test_selected_icon_twin_matches_its_icon_size) — not changed
            # here
            icon_size=scaled_clusters,
            # the twin publishes the ungated raw filter (the raw layer's
            # own is a token here)
            twin_filter="{{layer.raw_plate_filter}}",
        ),
        raw,
    ]
    return {
        "version": 8,
        "name": "{{layer.slug}}",
        "sources": {
            source_id: {
                "type": "vector",
                # Same contract as wd-accommodations: inline MLT tiles with
                # the group filter; maxzoom 14 — symbols re-place from z14
                # ancestors on deeper zooms.
                "tiles": [POI_TILE_URL_TEMPLATE],
                "encoding": "mlt",
                "minzoom": "{{layer.min_zoom}}",
                "maxzoom": 14,
                "promoteId": "slug",
            },
        },
        "sprite": [
            {
                "id": "{{layer.icon_root}}",
                "url": "{{env:MARTIN_TILE_URL}}/sdf_sprite/{{layer.sprite_collection}}",
            }
        ],
        "glyphs": GLYPHS,
        "layers": layers,
        "metadata": {
            "wd:slot_layers": [
                f"{source_id}-hover",
                f"{source_id}-clusters",
                f"{source_id}-selected",
                f"{source_id}-selected-icon",
                source_id,
            ],
            **_selected_twins_metadata(layers),
        },
    }


def poi_overlay_template_subset() -> dict[str, Any]:
    """``poi-overlay`` [subset] — the Leaflet-class twin.

    Same surgery as the accommodations twin (:func:
    `_accommodations_style_subset`): cluster nodes as the STATIC fallback
    sprite at ~1.35× the raw icon size (count-independent — the whitelist
    has no ``*`` to scale by count), the raw symbol as the same static
    sprite — no count labels, no text, no feature-state selection circle,
    no ``promoteId``. The icon-size ladders are BAKED (no knob: the
    whitelist has no multiplication, and a ``case`` between ladders is
    rejected by the validator) and the raw filter stays the static count
    filter (no ``all`` / ``>=`` in the whitelist). The raw icons take
    the row's ``raw_min_zoom`` like the full profile; below it the
    cluster icons stand in (the tile URL's ``cluster_max_zoom`` keeps
    the tiles clustered until then).
    """
    source_id = "wd-{{layer.slug}}"
    # REGULAR pack id (wd-<group>, bound as icon_root): the subset
    # consumer is Leaflet-class — it rasterizes sprite sheets as plain
    # images, and SDF packs are distance fields that render as noise
    # there. The regular /sprite/<group> pack carries the same icon names
    # (mono/amenity.<group> root fallback included).
    fallback = "{{layer.icon_root}}:mono/amenity.{{layer.slug}}"
    cluster_filter: list[Any] = [">", ["get", "count"], 1]
    icon_color: list[Any] = ["case", ["has", "color"], ["get", "color"], "#718096"]
    return {
        "version": 8,
        "name": "{{layer.slug}}",
        "sources": {
            source_id: {
                "type": "vector",
                "tiles": [POI_TILE_URL_TEMPLATE],
                "encoding": "mlt",
                "minzoom": "{{layer.min_zoom}}",
                "maxzoom": 14,
            },
        },
        "sprite": [
            {
                "id": "{{layer.icon_root}}",
                "url": "{{env:MARTIN_TILE_URL}}/sprite/{{layer.sprite_collection}}",
            }
        ],
        "glyphs": GLYPHS,
        "layers": [
            {
                # Cluster icons (count-independent here — the subset
                # whitelist has no ``*`` to scale by count; ~1.35× the raw
                # size at every zoom).
                "id": f"{source_id}-clusters",
                "type": "symbol",
                "source": source_id,
                "source-layer": GEOPLACES_SOURCE,
                "minzoom": "{{layer.min_zoom}}",
                "filter": cluster_filter,
                "layout": {
                    "icon-image": fallback,
                    "icon-size": _size_ladder(_AMENITY_CLUSTER_ICON_SIZE_STOPS),
                    "icon-allow-overlap": True,
                    "icon-ignore-placement": True,  # never evict basemap labels
                },
                "paint": {"icon-color": deepcopy(icon_color), "icon-opacity": 0.85},
            },
            {
                "id": source_id,
                "type": "symbol",
                "source": source_id,
                "source-layer": GEOPLACES_SOURCE,
                # the raw icons' own floor, as the full profile binds it
                "minzoom": "{{layer.raw_min_zoom}}",
                # Static count filter: the importance gate's ``raw_filter``
                # hook is full-profile only (no ``all`` / ``>=`` in the
                # whitelist).
                "filter": deepcopy(POI_RAW_COUNT_FILTER),
                "layout": {
                    "icon-image": fallback,
                    "icon-size": _size_ladder(_AMENITY_ICON_SIZE_STOPS),
                    "icon-allow-overlap": True,
                    "icon-ignore-placement": True,  # never evict basemap labels
                },
                "paint": {
                    "icon-color": deepcopy(icon_color),
                    "icon-opacity": [
                        "interpolate",
                        ["linear"],
                        ["zoom"],
                        5,
                        0.7,
                        10,
                        0.8,
                        13,
                        0.9,
                        16,
                        1,
                    ],
                },
            },
        ],
        "metadata": {"wd:slot_layers": [f"{source_id}-clusters", source_id]},
    }


#: The tile suffix that keeps a family's tiles fully CLUSTERED through
#: its transition zone (design D6 A′, forwarded parameter): the tile
#: function graduates places of ``importance >= importance_threshold``
#: raw between ``cluster_max_zoom + 1`` and ``+ cluster_low_zoom_offset``
#: (2) — a threshold no place reaches leaves every place clustered until
#: ``raw_min_zoom``, where the style's raw layer starts (nothing peels
#: out raw below a floor it would be hidden at). Validated by
#: :func:`tile_extra_params_problem` like any other value.
POI_TILE_EXTRA_PARAMS = "&importance_threshold=101"


def importance_gate(stops: tuple[tuple[int, int], ...]) -> list[Any]:
    """``importance >= step(zoom, z0 t0, z1 t1, …)`` — a zoom × importance
    gate: from zoom ``zN`` a place needs importance ``tN``. The filter's
    zoom is the FLOORED view zoom (MapLibre reparses overzoomed vector
    tiles), so stops above the source's ``maxzoom`` work too. The last
    stop is ``0`` — everything raw — by convention."""
    # step: input, the output BELOW the first stop (its threshold — the
    # layer's own floor keeps nothing out earlier), then the pairs
    flat: list[Any] = [["zoom"], stops[0][1]]
    for zoom, threshold in stops:
        flat.extend((zoom, threshold))
    return [">=", ["get", "importance"], ["step", *flat]]


def gated_filter(
    stops: tuple[tuple[int, int], ...] | None,
    *extra: list[Any],
) -> list[Any]:
    """Filter of a raw-only icon layer: ``count == 1`` (server-side
    clusters carry ``count > 1``), every ``extra`` condition and — unless
    ``None`` (no gate: everything raw) — the zoom × importance gate."""
    conditions: list[Any] = [["==", ["get", "count"], 1], *extra]
    if stops is not None:
        conditions.append(importance_gate(stops))
    return ["all", *conditions]


def _kind_condition(
    kinds: tuple[str, ...] | None, exclude: tuple[str, ...] | None
) -> Any:
    """``category_identifier`` in ``kinds`` / not in ``exclude`` — ``True``
    when neither is given.

    A ``match`` with a label array, not ``["in", x, ["literal", [...]]]``:
    styl v0.0.6 walks a ``literal``'s string array as an expression
    (E022 "unknown expression operator") while it accepts ``match`` labels
    — and MapLibre and the subset walker handle both."""
    if kinds:
        return ["match", ["get", "category_identifier"], list(kinds), True, False]
    if exclude:
        return ["match", ["get", "category_identifier"], list(exclude), False, True]
    return True


def poi_raw_filter(spec: AmenityOverlaySpec) -> list[Any]:
    """The raw-icon filter of one POI overlay: the count filter and the
    group's zoom × importance gate (:data:`AmenityOverlaySpec.gate`)."""
    return gated_filter(spec.gate)


def density_gate(stops: tuple[tuple[int, int], ...]) -> list[Any]:
    """``coalesce(isolation_m, 3000) >= step(zoom, z0 t0, z1 t1, …, zN 0)`` —
    the DENSITY gate of openspec ``poi-density-rank`` (design D6): a place
    draws from the first zoom at or above the layer's floor at which its
    isolation is at least the zoom's threshold. ``stops`` are
    ``(first zoom, threshold)`` pairs in metres, the first one the output
    BELOW the layer (its own floor keeps nothing out earlier) —
    ``((12, 2000), (13, 1000), (14, 600), (15, 300), (16, 0))`` reads
    "≥ 2,000 m until z13, ≥ 1,000 m until z14, ≥ 600 m until z15,
    ≥ 300 m until z16, everything from z16".

    The ONE clause a density-gated filter adds beside its importance
    condition — a top-level child of the filter's ``all``:

    * every read of the property COALESCES to the cap (a tile that lost
      the stage to the budget, or a cluster feature, carries none — both
      read as isolated: the gate fails OPEN, nothing is hidden; MapLibre
      logs a bare ``get`` of a missing property as an error and falls
      back to ``false``);
    * ``zoom`` is read ONLY inside the ``step``: the clause is
      zoom-dependent as a whole, so :func:`ungated_filter` (plates,
      twins, the published manifest filter) and the frontend's
      ``twinMirrorFilter`` drop it whole — a selected place rings and
      keeps its icon at any zoom;
    * the thresholds are NON-INCREASING and the last output is 0 (the
      count of admitted places never drops when zooming in);
    * the last stop equals the family's all-raw zoom — the last stop of
      the importance ladder when the filter has one — so the frontend's
      ``importanceGateAllRawZoom`` (the MAXIMUM last-stop zoom of every
      ``step`` on ``zoom`` in the raw filter) still returns the
      importance ladder's: a picked cluster member reveals where it
      always did (:func:`density_gate_problems` checks both).
    """
    if len(stops) < 2:
        msg = "a density ladder needs a first zoom and its all-raw stop"
        raise ValueError(msg)
    flat: list[Any] = [["zoom"], stops[0][1]]
    for zoom, threshold in stops[1:]:
        flat.extend((zoom, threshold))
    return [
        ">=",
        ["coalesce", ["get", POI_ISOLATION_FIELD], ISOLATION_CAP_M],
        ["step", *flat],
    ]


def density_gate_problems(clause: Any, all_raw_zoom: int | None = None) -> list[str]:
    """Why ``clause`` is not a valid density gate built by
    :func:`density_gate` (``[]`` = it is): a coalesced read, thresholds in
    metres non-increasing with 0 last, and — with ``all_raw_zoom`` — the
    last stop equal to it."""
    problems: list[str] = []
    if (
        not isinstance(clause, list)
        or len(clause) != 3
        or clause[0] != ">="
        or clause[1] != ["coalesce", ["get", POI_ISOLATION_FIELD], ISOLATION_CAP_M]
        or not isinstance(clause[2], list)
        or clause[2][:2] != ["step", ["zoom"]]
    ):
        return [
            f"{clause!r} is not a density gate (coalesce(isolation_m, 3000) >= step(zoom, …))"
        ]
    step = clause[2]
    outputs = [step[2], *step[4::2]]
    stops = step[3::2]
    if any(not isinstance(value, (int, float)) for value in outputs):
        problems.append("the density thresholds must be numbers (metres)")
    elif any(later > earlier for earlier, later in pairwise(outputs)):
        problems.append(f"the density thresholds must be non-increasing, got {outputs}")
    elif outputs[-1] != 0:
        problems.append(
            "the last density threshold must be 0 (everything draws once all raw)"
        )
    if all_raw_zoom is not None and stops and stops[-1] != all_raw_zoom:
        problems.append(
            f"the density ladder's last stop is z{stops[-1]} but the family's all-raw "
            f"zoom is z{all_raw_zoom} (the importance ladder's last stop)"
        )
    return problems


def _isolated_first_key() -> list[Any]:
    """The DENSITY variant of the raw icons' sort key (spec "Sort key ranks
    isolated places first"): ``-(importance × 10 + 2 × (5 − rank) + 5 when
    named)`` with ``rank`` 1–5 from the coalesced isolation (1 at ≥ 2,000 m,
    2 at ≥ 1,000 m, 3 at ≥ 500 m, 4 at ≥ 250 m, 5 below) — MapLibre places
    the lowest key first and the first-placed symbol wins a collision, so
    inside one kind (importance is quantized per kind) the more ISOLATED
    place wins, then the named one; across kinds importance still wins
    (its steps are ≥ 1 point = 10, the rank term spans 0–8, the named term
    5). The absolute stops — not zoom-scaled ones — keep the expression
    free of ``zoom`` (a zoom-dependent weight would have to be a top-level
    ``step``) and still order what a frame holds at a zoom."""
    iso = ["coalesce", ["get", POI_ISOLATION_FIELD], ISOLATION_CAP_M]
    rank: list[Any] = [
        "case",
        [">=", iso, 2000],
        1,
        [">=", iso, 1000],
        2,
        [">=", iso, 500],
        3,
        [">=", iso, 250],
        4,
        5,
    ]
    return [
        "-",
        0,
        [
            "+",
            ["*", 10, ["get", "importance"]],
            ["*", 2, ["-", 5, rank]],
            ["case", [">", ["length", ["coalesce", ["get", "name"], ""]], 0], 5, 0],
        ],
    ]


#: The density variant of :func:`_poi_sort_key` — the ``sort_key`` binding's
#: value once a family is density-gated (PR B of openspec
#: ``poi-density-rank``); the schema default stays today's key.
POI_RANK_SORT_KEY: list[Any] = _isolated_first_key()

#: The documented density-gated sample (``fixtures/styles/
#: poi-overlay-density-sample--medium--full.json``): the restaurant overlay
#: with ladder A of design D3 — 1,600 m until z13, 1,000 m until z14,
#: 600 m until z15, 300 m until z16, everything from z16 — beside the kind
#: floor 48, with ``isolation_m`` requested and ``isolation_floor=48``.
POI_DENSITY_SAMPLE_LADDER: tuple[tuple[int, int], ...] = (
    (12, 1600),
    (13, 1000),
    (14, 600),
    (15, 300),
    (16, 0),
)
POI_DENSITY_SAMPLE_FILTER: list[Any] = [
    "all",
    ["==", ["get", "count"], 1],
    [">=", ["get", "importance"], POI_KIND_FLOORS["restaurant"]],
    density_gate(POI_DENSITY_SAMPLE_LADDER),
]


def template_tile_fields(document: Mapping[str, Any]) -> str:
    """The ``fields`` value of a template document's first tile URL that
    carries one (binding tokens removed) — what a ``tile_extra_fields``
    binding of a row bound to this template appends to."""
    sources = document.get("sources") if isinstance(document, Mapping) else None
    if isinstance(sources, Mapping):
        for source in sources.values():
            if not isinstance(source, Mapping):
                continue
            for url in (
                source.get("tiles", []) if isinstance(source.get("tiles"), list) else []
            ):
                if isinstance(url, str) and "fields=" in url:
                    return template_fields(url)
    return ""


def tile_extra_fields_binding_problems(
    document: Mapping[str, Any], values: Mapping[str, Any]
) -> list[str]:
    """The ``tile_extra_fields`` binding of a row bound to ``document``
    (openspec ``poi-density-rank``): the value against the allowlist and
    the template's own ``fields`` list (:func:`tile_extra_fields_problem`),
    then the density rule tying every reader of ``isolation_m`` to the
    field and the floor (:func:`density_problems`). ``[]`` = nothing to
    reject. Shared by ``MapLayer.clean()``, ``MapStyleTemplate.clean()``
    and the seed gate."""
    problems: list[str] = []
    value = values.get("tile_extra_fields")
    if value is not None:
        problem = tile_extra_fields_problem(value, template_tile_fields(document))
        if problem is not None:
            problems.append(f"tile_extra_fields: {problem}")
    problems.extend(density_problems(values))
    return problems


def density_ladder(all_raw_zoom: int) -> tuple[tuple[int, int], ...]:
    """The proposal's STARTING ladder for a band that is all raw at
    ``all_raw_zoom`` (design D3, ladder B): 2,000 / 1,000 / 600 / 300 /
    0 from four zooms before the all-raw zoom. Data for the flip (PR B) —
    tuned per family on staging; the mechanism does not read it."""
    thresholds = (2000, 1000, 600, 300, 0)
    first = all_raw_zoom - (len(thresholds) - 1)
    return tuple((first + i, t) for i, t in enumerate(thresholds))


#: The per-family seed data of the flip (openspec ``poi-density-rank`` PR B,
#: NOT bound in PR A): the ``isolation_floor`` each family's tile URL
#: carries (its kind floor) and the starting ladders of its overlay
#: (ending at the overlay's all-raw zoom) and of its presence (ending at
#: the presence's).
POI_ISOLATION_FLOORS: dict[str, int] = dict(POI_KIND_FLOORS)


def reads_isolation(node: Any) -> bool:
    """Whether a filter or sort-key expression READS ``isolation_m``
    (the property name appears anywhere in it — as a ``get``, in a
    ``has``, a ``coalesce``)."""
    if isinstance(node, list):
        return any(reads_isolation(child) for child in node)
    return isinstance(node, str) and node == POI_ISOLATION_FIELD


def _extra_fields_tokens(value: object) -> list[str]:
    if not isinstance(value, str) or not value:
        return []
    return [token for token in value[1:].split(",") if token]


def _tile_params_names(value: object) -> list[str]:
    if not isinstance(value, str) or not value:
        return []
    return [part.partition("=")[0] for part in value[1:].split("&")]


def density_problems(values: Mapping[str, Any]) -> list[str]:
    """The seed gate's density rule (spec "Seed gate ties filter, sort key,
    tile field and floor together"): every bound filter (``*_filter``,
    the icon layers') or ``sort_key`` that READS ``isolation_m`` needs the
    row's tile URL to BOTH request the field through ``tile_extra_fields``
    AND set ``isolation_floor`` through ``tile_extra_params`` — otherwise
    the tile carries no property, the gate passes everything and the key
    is inert, silently. ``raw_plate_filter`` / ``*_plate_filter`` (what
    the selection plate and the icon twin admit) must NOT read it at all:
    they are the ungated forms (the density clause is zoom-dependent as a
    whole). The field without a reader and the floor without the field
    are accepted (harmless). Each message names the binding and the
    missing piece."""
    field_requested = POI_ISOLATION_FIELD in _extra_fields_tokens(
        values.get("tile_extra_fields")
    )
    floor_set = POI_ISOLATION_FLOOR_PARAM in _tile_params_names(
        values.get("tile_extra_params")
    )
    problems: list[str] = []
    for key, value in values.items():
        if not isinstance(key, str) or not reads_isolation(value):
            continue
        if key.endswith("_plate_filter"):
            problems.append(
                f"{key} reads {POI_ISOLATION_FIELD}: selection plates and icon twins "
                "are the UNGATED form of their icon filter — the density clause is "
                "zoom-dependent as a whole and must not be in it"
            )
            continue
        if key == "sort_key" or key.endswith("_filter"):
            if not field_requested:
                problems.append(
                    f"{key} reads {POI_ISOLATION_FIELD} but tile_extra_fields does not "
                    f"request it (',{POI_ISOLATION_FIELD}') — the tiles would carry no "
                    "property and the gate would pass everything, silently"
                )
            if not floor_set:
                problems.append(
                    f"{key} reads {POI_ISOLATION_FIELD} but tile_extra_params sets no "
                    f"{POI_ISOLATION_FLOOR_PARAM} — the tile function's isolation stage "
                    "does not run without the family's floor"
                )
    return problems


#: Per-group binding values of the ten POI overlays — the former
#: ``AmenityOverlaySpec`` band fields as DATA (design D10): the group is
#: the category tree and its sprite collection, the icon names start with
#: the group's sprite id, the two band zooms ride the tile URL and the
#: label step, and since 2026-12-24 the raw icons carry their own floor
#: and importance gate. The overlay floor stays the row's ``min_zoom``
#: column (built-in ``{{layer.min_zoom}}`` — the clusters' floor);
#: name/description/order stay catalog fields on the row.
POI_BINDINGS: dict[str, dict[str, Any]] = {
    spec.subtree: {
        "category_tree": spec.subtree,
        "sprite_collection": spec.subtree,
        "icon_root": f"wd-sdf-{spec.subtree}",
        "cluster_max_zoom": spec.cluster_max_zoom,
        "max_label_zoom": spec.max_label_zoom,
        "raw_min_zoom": spec.raw_min_zoom,
        "raw_filter": poi_raw_filter(spec),
        # … and the same without its zoom gate: the selection plate's raw
        # branch and the icon twin admit it
        "raw_plate_filter": ungated_filter(poi_raw_filter(spec)),
        "tile_extra_params": f"&importance_threshold={spec.graduation}",
        # the density hooks (openspec poi-density-rank) ship DISABLED: no
        # extra tile field, today's sort key. The flip (PR B) binds
        # ``,isolation_m``, ``&isolation_floor=<POI_ISOLATION_FLOORS[group]>``
        # (after the graduation threshold), the density clause inside
        # ``raw_filter`` and ``POI_RANK_SORT_KEY`` — data, not code.
        "tile_extra_fields": "",
        "sort_key": _poi_sort_key(),
    }
    for spec in AMENITY_OVERLAYS.values()
}

#: The tile-URL facts a presence row shares with its overlay (design D5:
#: one URL, one tile cache — toggling the overlay reuses the tiles the
#: presence already fetched).
POI_TILE_BINDING_KEYS: tuple[str, ...] = (
    "category_tree",
    "cluster_max_zoom",
    "max_label_zoom",
    "tile_extra_params",
    "tile_extra_fields",
)


def poi_bindings(group: str, profile: str = "full") -> dict[str, Any]:
    """The seed bindings of one POI group for a profile (a copy).

    Full and subset rows carry the same group facts; only ``icon_root``
    differs — the SDF pack id ``wd-sdf-<group>`` on the full profile, the
    regular pack id ``wd-<group>`` on the subset twin.
    """
    values = dict(POI_BINDINGS[group])
    if profile == "subset":
        values["icon_root"] = f"wd-{group}"
        # no importance gate in the subset: it keeps everything clustered
        # through the transition zone and starts its raw layer where the
        # tiles stop clustering (no graduation, nothing vanishes)
        values["raw_min_zoom"] = AMENITY_OVERLAYS[group].subset_raw_min_zoom
        values["tile_extra_params"] = POI_TILE_EXTRA_PARAMS
        # the subset template's raw filter is static (no ``all`` /
        # ``>=`` in the whitelist) — its schema declares no ``raw_filter``
        # and no derived ``raw_plate_filter`` (it has no plate and no twin)
        values.pop("raw_filter")
        values.pop("raw_plate_filter")
        # the subset template has no sort-key binding (not in the
        # whitelist); its tile_extra_fields (empty) rides the URL template
        values.pop("sort_key")
    return values


# ── The POI families' passive presence (owner 2026-12-24) ──────────────
#
# "Presence POIs are too early and it should not collide. Hide by
# importance. Only show when zoomed in (depends a bit on which poi, most
# at street level, main transport a bit earlier)." Supersedes "icons
# always draw" (D5) and "accommodations presence never claims space"
# (2026-11-23): every passive icon is collision-aware, least important
# first to go, and gated by zoom × importance.

#: Where :func:`compose_basemap_style` places a presence band. MapLibre
#: places the LAST layer of a style first and the first-placed symbol
#: wins a collision, so a band "below the street labels" in the document
#: yields to them.
PLACEMENT_KEEPER_BAND = "keeper-band"
PLACEMENT_STREET_LABELS = "street-labels"
PRESENCE_PLACEMENTS: tuple[str, ...] = (PLACEMENT_KEEPER_BAND, PLACEMENT_STREET_LABELS)
#: The TOP of the whole layer list: a band placed before EVERY other symbol
#: layer (the basemap's place labels included) and drawn above the
#: overlays. Only the rail/metro stations ride it (advisor 2026-12-24:
#: Bern HB must win against the "Bern" city label at z13 without
#: ``icon-allow-overlap``); not a binding choice, so not in
#: :data:`PRESENCE_PLACEMENTS`.
PLACEMENT_TOP = "top"
#: Just BELOW the interactive overlays' slot — between the labels an
#: active overlay may displace (place ranks ≥ 15, streets, minor water)
#: and the keepers (every peak, place rank ≤ 14): a band here yields to
#: an overlay icon and to every keeper, and displaces a rank-≥15 village
#: name (advisor 2026-12-27). The plain rail/metro halts ride it — the
#: route-rich stations stay on the ``top``; reversible by moving them
#: back. Not a binding choice.
PLACEMENT_BELOW_OVERLAYS = "below-overlays"

#: Every placement the composer reads off a layer's ``metadata`` (the
#: two bindable ones plus the two fixed tiers).
_COMPOSED_PLACEMENTS: tuple[str, ...] = (
    PLACEMENT_KEEPER_BAND,
    PLACEMENT_STREET_LABELS,
    PLACEMENT_BELOW_OVERLAYS,
    PLACEMENT_TOP,
)

#: Layer metadata key carrying a band's placement (the composer reads it;
#: a layer without it takes the keeper band).
PRESENCE_PLACEMENT_KEY = "wd:placement"


@dataclass(frozen=True)
class PresenceBand:
    """One icon band of a family's passive presence: a layer triple
    (selection plate, its icon twin, the icon+name layer) with its own
    floor, gate and placement."""

    #: first zoom of the icons (the layer's ``minzoom``)
    min_zoom: int
    #: first zoom of the names (icons first, names a zoom or more later)
    label_min_zoom: int
    placement: str
    #: (zoom, minimum importance) stops — ``None``: no importance gate
    gate: tuple[tuple[int, int], ...] | None
    #: restrict the band to these ``category_identifier`` values …
    kinds: tuple[str, ...] | None = None
    #: … or exclude these ones
    exclude_kinds: tuple[str, ...] | None = None
    #: names only for places of at least this importance (their icons
    #: follow the gate) — 0: every place that is drawn is named
    label_min_importance: int = 0
    #: kinds named from ``label_early_zoom`` (before everyone else's
    #: ``label_min_zoom``) — the hospitals and clinics, while police,
    #: fire stations and mountain rescue wait for the street level
    label_early_kinds: tuple[str, ...] | None = None
    label_early_zoom: int = 0
    #: an EMPTY band — the main band of a family whose presence rides the
    #: minor band only (:func:`low_tier_presence`): its layers exist (the
    #: template always carries both bands) but match nothing
    match_nothing: bool = False

    def filter(self) -> list[Any]:
        if self.match_nothing:
            return list(MATCHES_NOTHING)
        return gated_filter(self.gate, _kind_condition(self.kinds, self.exclude_kinds))

    def plate_filter(self) -> list[Any]:
        """The band's filter without its zoom gate (:func:`ungated_filter`)
        — what the band's selection plate and its icon twin admit. The
        band's kind split stays: the plate is opaque and is raised above
        the icons, so a plate matching the OTHER band's places covered a
        selected icon there (advisor 2026-12-25 — centre pixels 100 % →
        0 %); the gate goes: a selected place rings at any zoom."""
        return ungated_filter(self.filter())

    def early_label_zoom(self) -> int:
        """The early names' zoom — a band without early kinds binds one
        zoom below its labels (an ascending ``step`` needs distinct
        zooms; the empty filter keeps the stop at 0 px)."""
        if self.label_early_kinds:
            return self.label_early_zoom
        return max(0, min(self.label_min_zoom, 23) - 1)

    def early_label_filter(self) -> list[Any]:
        if not self.label_early_kinds:
            return list(MATCHES_NOTHING)
        return _kind_condition(self.label_early_kinds, None)


@dataclass(frozen=True)
class PresenceSpec:
    """A POI family's passive presence: the PRIMARY band (the layer ids
    the frontend knows — ``wd-basemap-<family>-{selected,selected-icon,
    icons}``) and an optional MINOR band (``…-minor-*``): the two bands
    differ in tier (a hospital above the street labels, a practice below
    them) or in floor (a sports shop z14, a bike-share dock z16)."""

    primary: PresenceBand
    minor: PresenceBand | None = None


#: ``category_identifier`` of the bike-share/rental kind — the one
#: outdoor kind that is a carpet rather than a service (110 docks in the
#: Bern z14 phone viewport, all at importance ≥ 75: importance cannot
#: tell them from the sports shops, a kind floor can).
BIKE_RENTAL_KIND = "outdoor_services.bike_rental"

#: The health kinds that are FACILITIES (above the street labels):
#: everything else in the family is a practice or a pharmacy.
HEALTH_FACILITY_KINDS: tuple[str, ...] = (
    "hospital",
    "clinic",
    "mountain_rescue",
    "police",
    "fire_station",
)


def _health_kind(kind: str) -> str:
    return f"health_and_emergency.{kind}"


#: ``label_min_zoom`` of a band that is never named (the binding's
#: ``min(…, 23)`` keeps its early/later zoom steps ascending and ≤ 24).
NO_LABEL_ZOOM: int = 23

#: ``category_identifier`` of the bike-share/rental kind — the one
#: The families with a passive basemap presence and their bands (advisor
#: 2026-12-24; densities verified on the lane tiles — Bern, phone
#: viewport 360×800 CSS px):
#:
#: * health_and_emergency — facilities (hospital, clinic, mountain
#:   rescue, police, fire station): z13 ≥ 65 (hospitals, the top clinics),
#:   z15 ≥ 60, z16 ≥ 45, z17 all, hospital/clinic names z16, the rest z17,
#:   ABOVE the street labels;
#:   practices & pharmacies (doctor, dentist, optician, pharmacy): z15
#:   ≥ 60, z16 ≥ 45, z17 all, names z17, BELOW the street labels;
#: * outdoor_services — everything but bike docks: z14 ≥ 75, z15 ≥ 75,
#:   z16 all, no names (z18), above; bike docks z16, unnamed, below;
#: * restaurant — z15 ≥ 65 (the top restaurants), z16 ≥ 50 (no fast
#:   food: its range tops at 45), z17 all, NO names, BELOW the street
#:   labels;
#: * the seven low-tier families (groceries, shopping, tourism, services,
#:   finance, utilities, automotive) — by RULE (:func:`low_tier_presence`,
#:   owner decision 2026-12-27: "Most or even all should have a presence
#:   layer. No conflicts."): the overlay's band one or two zooms later
#:   (:data:`POI_LOW_TIER_PRESENCE_SHIFT`), all raw at z16 at the latest,
#:   NO names, BELOW the street labels, carried by the MINOR band — the
#:   main band is empty, so nothing of these families competes with
#:   transit, health or accommodations. E.g. groceries/shopping/services/
#:   finance z14 ≥ 60, z15 ≥ 50, z16 all; tourism z12 ≥ 70 … z16 all;
#:   utilities/automotive z14 ≥ 60, z15 ≥ 50, z16 all.

#: A filter that matches no feature — the minor band of a family without
#: one and the main band of a low-tier family (the template always
#: carries both bands; an empty layer costs nothing and keeps the grammar
#: one template).
MATCHES_NOTHING: list[Any] = ["==", ["get", "count"], -1]

#: The zoom an empty band starts at — never reached (the filter matches
#: nothing anyway).
NEVER_ZOOM: int = 24

#: The latest zoom at which a presence shows everything (a family whose
#: overlay is all-raw later than z15 gets a presence all-raw at z16).
PRESENCE_ALL_RAW_CAP: int = 16

#: The POI families whose presence follows :func:`low_tier_presence` —
#: food, retail and services (the advisor's LOW tier), in the overlays'
#: catalog order.
POI_LOW_TIER_FAMILIES: tuple[str, ...] = (
    "groceries",
    "shopping",
    "tourism",
    "services",
    "finance",
    "utilities",
    "automotive",
)

#: How many zooms later than its overlay each low-tier presence starts
#: (advisor 2026-12-27, density: Bern z15 read ~43 icons of a target ≈ 35
#: per phone viewport). One zoom for tourism and the two z13 overlays;
#: TWO for groceries, shopping, services and finance — they start at z14
#: with the overlay's graduation bar (60 at z14, 50 at z15, all at z16)
#: instead of z13.
POI_LOW_TIER_PRESENCE_SHIFT: dict[str, int] = {
    "groceries": 2,
    "shopping": 2,
    "services": 2,
    "finance": 2,
    "tourism": 1,
    "utilities": 1,
    "automotive": 1,
}


def _one_zoom_later(
    gate: tuple[tuple[int, int], ...], cap: int, shift: int = 1
) -> tuple[tuple[int, int], ...]:
    """An overlay ladder shifted ``shift`` zooms later, nothing beyond
    ``cap`` (a stop that would pass it takes ``cap``; an earlier stop
    landing on the same zoom gives way to it)."""
    shifted: dict[int, int] = {min(zoom + shift, cap): bar for zoom, bar in gate}
    return tuple(sorted(shifted.items()))


def low_tier_presence(spec: AmenityOverlaySpec) -> PresenceSpec:
    """The presence of a low-tier family (owner decision 2026-12-27):
    the overlay's band one or two zooms later
    (:data:`POI_LOW_TIER_PRESENCE_SHIFT` — the overlay shows earlier than
    its presence, as for tier A), everything raw at
    :data:`PRESENCE_ALL_RAW_CAP` at the latest, never named, in the MINOR
    band under the street labels. The main band is empty
    (``match_nothing``, never reached): the template carries both bands
    and the frontend claims both icon layers, so the family's ids stay
    the ones the grammar defines while nothing of it competes with
    transit, health or accommodations. The tiles are the overlay's
    (:func:`poi_presence_bindings` copies its tile-URL bindings)."""
    shift = POI_LOW_TIER_PRESENCE_SHIFT[spec.subtree]
    return PresenceSpec(
        primary=PresenceBand(
            min_zoom=NEVER_ZOOM,
            label_min_zoom=NO_LABEL_ZOOM,
            placement=PLACEMENT_KEEPER_BAND,
            gate=None,
            match_nothing=True,
        ),
        minor=PresenceBand(
            min_zoom=spec.raw_min_zoom + shift,
            label_min_zoom=NO_LABEL_ZOOM,
            placement=PLACEMENT_STREET_LABELS,
            gate=_one_zoom_later(spec.gate, PRESENCE_ALL_RAW_CAP, shift),
        ),
    )


POI_PRESENCE_SPECS: dict[str, PresenceSpec] = {
    "health_and_emergency": PresenceSpec(
        primary=PresenceBand(
            min_zoom=13,
            # owner list (2026-12-24, round 3): hospitals and clinics are
            # named from z16, police, fire stations and mountain rescue
            # from z17
            label_min_zoom=17,
            placement=PLACEMENT_KEEPER_BAND,
            gate=((13, 65), (15, 60), (16, 45), (17, 0)),
            kinds=tuple(_health_kind(kind) for kind in HEALTH_FACILITY_KINDS),
            label_early_kinds=(_health_kind("hospital"), _health_kind("clinic")),
            label_early_zoom=16,
        ),
        minor=PresenceBand(
            min_zoom=15,
            label_min_zoom=17,
            placement=PLACEMENT_STREET_LABELS,
            # practices & pharmacies: the z15 bar a little higher since
            # 2026-12-27 (advisor, Bern z15 density)
            gate=((15, 65), (16, 45), (17, 0)),
            exclude_kinds=tuple(_health_kind(kind) for kind in HEALTH_FACILITY_KINDS),
        ),
    ),
    "outdoor_services": PresenceSpec(
        primary=PresenceBand(
            min_zoom=14,
            # no presence names (advisor 2026-12-24); z18 at the earliest
            label_min_zoom=18,
            placement=PLACEMENT_KEEPER_BAND,
            # advisor 2026-12-27 (Bern z15 density): the z15 bar 70 → 75
            gate=((14, 75), (15, 75), (16, 0)),
            exclude_kinds=(BIKE_RENTAL_KIND,),
        ),
        minor=PresenceBand(
            min_zoom=16,
            label_min_zoom=19,  # unnamed on every phone zoom
            placement=PLACEMENT_STREET_LABELS,
            gate=None,
            kinds=(BIKE_RENTAL_KIND,),
        ),
    ),
    "restaurant": PresenceSpec(
        primary=PresenceBand(
            min_zoom=15,
            # owner 2026-12-24 (round 3): no presence names for
            # restaurants — the icons only (the overlay names them)
            label_min_zoom=NO_LABEL_ZOOM,
            placement=PLACEMENT_STREET_LABELS,
            # advisor 2026-12-27 (Bern z15 density, target ≈ 35 per phone
            # viewport): the z15 bar 60 → 65, z16 48 → 50
            gate=((15, 65), (16, 50), (17, 0)),
        ),
    ),
    # the low-tier families by rule (owner 2026-12-27), in the overlays'
    # catalog order
    **{
        family: low_tier_presence(spec)
        for family, spec in AMENITY_OVERLAYS.items()
        if family in POI_LOW_TIER_FAMILIES
    },
}
POI_PRESENCE_FAMILIES: tuple[str, ...] = tuple(POI_PRESENCE_SPECS)


def _overlay_all_raw_zoom(spec: AmenityOverlaySpec) -> int:
    """The zoom from which an overlay's importance ladder passes everything."""
    return spec.gate[-1][0]


def _presence_all_raw_zoom(family: str) -> int:
    """The zoom from which a family's presence passes everything (the
    band that carries it: the minor one of a low-tier family)."""
    spec = POI_PRESENCE_SPECS[family]
    band = (
        spec.minor
        if (spec.minor is not None and spec.primary.match_nothing)
        else spec.primary
    )
    assert band.gate is not None, family
    return band.gate[-1][0]


#: The starting density ladders per family — (overlay stops, presence
#: stops), each ending at its band's all-raw zoom (design D3, ladder B;
#: PR B of openspec ``poi-density-rank`` binds and tunes them, PR A only
#: defines them). Health facilities keep their importance ladder in PR B
#: (no density clause) — the data is still here for completeness.
POI_DENSITY_LADDERS: dict[
    str, tuple[tuple[tuple[int, int], ...], tuple[tuple[int, int], ...]]
] = {
    spec.subtree: (
        density_ladder(_overlay_all_raw_zoom(spec)),
        density_ladder(_presence_all_raw_zoom(spec.subtree)),
    )
    for spec in AMENITY_OVERLAYS.values()
}


def poi_presence_bindings(family: str) -> dict[str, Any]:
    """The seed bindings of one family's presence row (a copy).

    The family's own facts (``family``, ``sprite_collection``) plus the
    group's tile-URL values from :data:`POI_BINDINGS` — the presence tile
    URL takes the same bindings as the overlay's, so both request
    identical tiles — and the two bands': filters and placements (the
    primary band's floor is the row's ``min_zoom`` column). A family
    without a minor band binds the never-reaching empty band. No label
    bindings since 2026-12-27 (owner: no presence names) — the schema's
    label keys are optional and inert.
    """
    spec = POI_PRESENCE_SPECS[family]
    minor = spec.minor
    values: dict[str, Any] = {
        key: POI_BINDINGS[family][key] for key in POI_TILE_BINDING_KEYS
    }
    values.update(
        family=family,
        sprite_collection=family,
        # the overlay's sort key (today's; the density variant once flipped)
        sort_key=deepcopy(POI_BINDINGS[family]["sort_key"]),
        primary_filter=spec.primary.filter(),
        primary_plate_filter=spec.primary.plate_filter(),
        primary_placement=spec.primary.placement,
        minor_filter=minor.filter() if minor is not None else list(MATCHES_NOTHING),
        minor_plate_filter=(
            minor.plate_filter() if minor is not None else list(MATCHES_NOTHING)
        ),
        minor_placement=minor.placement
        if minor is not None
        else PLACEMENT_STREET_LABELS,
        minor_min_zoom=minor.min_zoom if minor is not None else NEVER_ZOOM,
    )
    return values


#: The icon floor of a family's presence row — its primary band's (the
#: row's ``min_zoom`` column; the frontend's click gate trusts the LOWEST
#: floor ever served, so raising it needs no frontend change).
def poi_presence_floor(family: str) -> int:
    return POI_PRESENCE_SPECS[family].primary.min_zoom


def poi_presence_template() -> dict[str, Any]:
    """``poi-presence`` [full] — the POI families' passive basemap presence.

    The accommodations presence grammar (:func:`accommodations_presence_style`)
    with the family as an explicit binding (the row slug ends in
    ``-presence``, design D5): source ``wd-basemap-{{layer.family}}``, layer
    ids ``wd-basemap-{{layer.family}}-`` + ``{selected,selected-icon,icons}``
    — the always-replace namespace the frontend derives from the overlay's
    slug and hides while the interactive overlay is on — and a sprite
    entry that REUSES the overlay's sprite id ``wd-sdf-{{layer.family}}``
    under the same URL (MapLibre admits one sprite id per URL; same id +
    same URL is left alone). The tile URL is the overlay template's
    (:data:`POI_TILE_URL_TEMPLATE` — same bindings incl.
    ``tile_extra_params``), so toggling the overlay reuses the tiles the
    presence already fetched. Full profile only (SDF halo paints,
    ``symbol-sort-key``); composition is the explicit ``presence_layers``
    opt-in per basemap and never applies to subset basemap rows.

    TWO bands (owner 2026-12-24 — "too early, it should not collide, hide
    by importance"): the PRIMARY band (the ids the frontend knows) and a
    MINOR band (``…-minor-{selected,selected-icon,icons}``) — a family
    splits by tier (a hospital above the street labels, a practice below
    them) or by floor (a sports shop z14, a bike-share dock z16). Each
    band is collision-aware (``icon-allow-overlap`` false,
    ``icon-ignore-placement`` false, zoom-scaled ``icon-padding``) and
    importance-sorted (least important hidden first), is gated by its
    bound filter (zoom × importance, optionally by kind), and draws
    NOTHING but icons: since 2026-12-27 (owner, binding: "don't show
    labels for presence … except very important transport") no POI
    presence carries a name — the label zoom bindings the rows still
    carry are inert. Each plate has its icon twin
    (:func:`_selected_icon_twin` — no text), listed in the
    ``wd:selected_twins`` manifest the bound document carries. A family
    without a minor band binds the empty one (matches nothing).
    """
    # the always-replace namespace (frontend twin: presenceLayerPrefix
    # derives ``wd-basemap-<overlay slug>-`` from the overlay's slug)
    namespace = "wd-basemap-{{layer.family}}-"
    source = "wd-basemap-{{layer.family}}"
    sprite_id = "wd-sdf-{{layer.family}}"
    icon_image: list[Any] = [
        "coalesce",
        [
            "image",
            [
                "concat",
                f"{sprite_id}:mono/amenity.",
                ["get", "category_identifier"],
            ],
        ],
        ["image", f"{sprite_id}:mono/amenity.{{{{layer.family}}}}"],
    ]
    icon_paint: dict[str, Any] = {
        "icon-color": ["coalesce", ["get", "color"], "#718096"],
        "icon-halo-color": "#ffffff",
        "icon-halo-width": _size_ladder(_PRESENCE_HALO_STOPS),
        "icon-halo-blur": 0,
    }
    ring: list[Any] = [
        "case",
        ["to-boolean", ["feature-state", "color"]],
        ["feature-state", "color"],
        "#2673bf",
    ]

    def band(key: str, suffix: str, minzoom: int | str) -> list[dict[str, Any]]:
        """One band — plate, twin, icons, in document order (the twin is
        DERIVED from the icon layer, :func:`_selected_icon_twin`, and sits
        right after its plate). ``key`` names the band's bindings:
        ``{{layer.<key>filter}}`` (icons and hover plate — the gate
        included), ``{{layer.<key>plate_filter}}`` (selection plate and
        twin — the same split without the gate) and
        ``{{layer.<key>placement}}``."""
        placement_token = "{{layer." + key + "placement}}"
        filter_token = "{{layer." + key + "filter}}"
        plate_filter_token = "{{layer." + key + "plate_filter}}"
        plate = _presence_plate(
            layer_id=f"{namespace}{suffix}selected",
            source=source,
            source_layer=GEOPLACES_SOURCE,
            # the band's split WITHOUT the gate (never the bare count
            # filter): the plate is opaque and raised above the icons —
            # matching the other band's places too it covered a selected
            # icon there (advisor 2026-12-25)
            filt=plate_filter_token,
            ring=ring,
            radius=_presence_plate_radius(),
        )
        icons: dict[str, Any] = {
            "//#id": "mono icons in the category color, never named - "
            "collision-aware (the least important icon yields first, the "
            "box is claimed), importance-gated by the bound filter",
            "id": f"{namespace}{suffix}icons",
            "type": "symbol",
            "source": source,
            "source-layer": GEOPLACES_SOURCE,
            "minzoom": minzoom,
            "filter": filter_token,
            "metadata": {PRESENCE_PLACEMENT_KEY: placement_token},
            "layout": {
                "icon-image": icon_image,
                "icon-size": _size_ladder(_PRESENCE_ICON_SIZE_STOPS),
                "icon-padding": _PRESENCE_ICON_PADDING,
                # the binding (default today's key): the density variant of
                # poi-density-rank ranks isolated places first inside a kind
                "symbol-sort-key": "{{layer.sort_key}}",
            },
            "paint": {**icon_paint},
        }
        # the hover plate rides its icons' tier (:func:`compose_basemap_style`
        # splits a block's layers by this key): a low-tier icon sits below
        # the street labels, the plate must stay right below IT — and it
        # takes the icons' floor and gate (a tap target, :func:`_hover_plate`);
        # the selection plate and twin are raised by the frontend anyway
        hover = _hover_plate(plate, icons)
        hover["metadata"] = deepcopy(icons["metadata"])
        return [
            hover,
            plate,
            # the twin publishes the same ungated filter (the icon layer's
            # is a token here — the derived one could not be computed)
            _selected_icon_twin(
                plate=plate, icon_layer=icons, twin_filter=plate_filter_token
            ),
            icons,
        ]

    layers: list[dict[str, Any]] = [
        *band("primary_", "", "{{layer.min_zoom}}"),
        *band("minor_", "minor-", "{{layer.minor_min_zoom}}"),
    ]
    return {
        "version": 8,
        "name": "{{layer.family}}-presence",
        "glyphs": GLYPHS,
        "sprite": [
            {
                "id": sprite_id,
                "url": "{{env:MARTIN_TILE_URL}}/sdf_sprite/{{layer.sprite_collection}}",
            }
        ],
        "sources": {
            source: {
                "type": "vector",
                "tiles": [POI_TILE_URL_TEMPLATE],
                "encoding": "mlt",
                # no source ``minzoom``: a floor above ``maxzoom`` (restaurant
                # z15 on z14 tiles) is a spec violation (styl E013) and the
                # layers' own ``minzoom`` already keeps every tile unrequested
                # below the floor
                "maxzoom": 14,
                # same stable identity as the interactive overlay
                "promoteId": "slug",
            }
        },
        "layers": layers,
        # the twins' manifest — what the frontend reads instead of
        # guessing twins by suffix; compose_basemap_style merges it into
        # every basemap this block composes into
        "metadata": _selected_twins_metadata(layers),
    }


# The importance-gate hooks' schema descriptions (spec "Optional importance
# gate" — the facts the schemas must state).
_TILE_EXTRA_PARAMS_DESCRIPTION = (
    "Appended verbatim to the tile URL after cache_ttl_days=1 — the "
    "importance gate's tile-parameter hook (design D6 A′). The seed binds "
    '"&importance_threshold=<the family\'s graduation line>" since '
    "2026-12-24 (round 3): places at or above it are raw features from "
    "the transition zone's start (cluster_max_zoom + 1), the rest stay "
    "clustered until the zone ends — the overlay's density grows with "
    "zoom instead of dropping out at z12-13. The SUBSET twins bind "
    '"&importance_threshold=101" (nothing graduates). With a threshold '
    'of e.g. "&importance_threshold=65" and cluster_max_zoom 9: '
    "everything stays clustered through z9, places of importance ≥ 65 "
    "are raw from z10 while the rest stay clustered (gated "
    "places stay CLUSTERED instead of vanishing). Needs NO frontend change "
    "— but may only set cluster parameters the frontend forwards on cluster "
    "clicks: importance_threshold, cluster_max_zoom, cluster_radius_m, "
    "cluster_ref_zoom (cluster_low_zoom_offset would desync a clicked "
    "cluster's members until the frontend forwards it); the seed rejects "
    "any other parameter, and any value the tile function cannot take (an "
    "importance_threshold outside PostgreSQL's integer range, a zoom "
    "outside 0–24, a radius beyond the planet). ONE non-cluster parameter "
    "is allowed: isolation_floor, an integer 0–100 — the family's kind "
    "floor for the tile function's isolation stage (openspec "
    "poi-density-rank): it shapes no cluster (the near endpoint never "
    "reads it, the frontend fetches tile URLs as they are served) and the "
    "tile function runs the stage only with isolation_m in fields "
    "(tile_extra_fields). Empty = off."
)
_TILE_EXTRA_FIELDS_DESCRIPTION = (
    "Extra opt-in tile properties appended to the tile URL's fields list "
    '(after elevation), comma-prefixed: ",isolation_m" requests the '
    "place's isolation (openspec poi-density-rank) — the distance in "
    "metres to the 20th nearest drawable place of the family (importance "
    ">= the isolation_floor of tile_extra_params), capped at 3,000 m, "
    "computed by the tile function per tile build (no stored field). "
    "Raw features and the transition zone's graduated individuals carry "
    "it, cluster features never do. A filter or sort key that reads "
    "isolation_m is rejected unless this binding names it AND "
    "tile_extra_params sets isolation_floor. Allowed tokens: isolation_m. "
    "Empty = off (the seed's value until the density gate is enabled)."
)
_SORT_KEY_DESCRIPTION = (
    "symbol-sort-key of the raw icon layer (ascending: MapLibre places the "
    "lowest key first and the first-placed symbol wins a collision). The "
    "default is today's key -(importance × 10 + 5 when named). The "
    "density variant of openspec poi-density-rank adds an isolation term "
    "inside a kind: -(importance × 10 + 2 × (5 − rank) + 5 when named), "
    "rank 1–5 from the coalesced isolation_m (1 at ≥ 2,000 m … 5 below "
    "250 m) — the more isolated place wins a collision, importance still "
    "wins across kinds, and the expression never reads zoom (a "
    "zoom-dependent weight would have to be a top-level step). Binding the "
    "density variant requires tile_extra_fields ,isolation_m and an "
    "isolation_floor in tile_extra_params. Cluster layers keep their "
    "fixed key."
)
_RAW_FILTER_DESCRIPTION = (
    "Filter of the raw-icon layer: raw places only (count == 1) plus the "
    "group's zoom × importance gate — the importance gate's style-level "
    "hook (design D6 A), seeded since 2026-12-24 with the family's bands "
    "(opening at its graduation threshold in the transition zone), e.g. "
    '["all", ["==", ["get", "count"], 1], [">=", ["get", "importance"], '
    '["step", ["zoom"], 60, 14, 48, 15, 0, 16]]]: importance ≥ 60 until '
    "z14, ≥ 48 until z15, everything from z16. The documented example "
    "(design D6) is importance ≥ 65 until z11, ≥ 50 until z13, ≥ 30 until "
    "z14, nothing from z14 on — 65, 11, 50, 13, 30, 14, 0 — flattening at "
    "z14 BY CHOICE. The filter's zoom is the "
    "FLOORED VIEW zoom (MapLibre reparses overzoomed vector tiles), so "
    "stops above the source's maxzoom remain possible. Hides icons only; "
    "tiles are unchanged. REPLACED CLIENT-SIDE by the frontend's type "
    "filter on the layers listed in the filter config (map.setFilter) "
    "until a frontend change composes authored filters — the raw floor "
    "(raw_min_zoom) holds regardless. Choose thresholds per group against "
    "the real importance distribution. The documented example is pinned by "
    "fixtures/styles/poi-overlay-gated-sample--medium--full.json. BESIDE the "
    "importance condition a full-profile filter MAY carry the DENSITY clause "
    "of openspec poi-density-rank — one top-level clause, "
    '[">=", ["coalesce", ["get", "isolation_m"], 3000], ["step", ["zoom"], '
    "T0, z1, T1, …, zN, 0]] (thresholds in metres, non-increasing, the last "
    "stop = the importance ladder's, zoom read only inside the step): a place "
    "draws from the first zoom at which its isolation_m is at least the "
    "threshold; the importance condition may then be the family's kind floor "
    "(no kind-wide holes: a kind no longer pops in as a block). Needs "
    "tile_extra_fields ,isolation_m and an isolation_floor in "
    "tile_extra_params (the seed gate rejects the clause without them — the "
    "gate would pass everything, silently). Pinned by "
    "fixtures/styles/poi-overlay-density-sample--medium--full.json; disabled "
    "in the seed until that change's flip."
)
_RAW_MIN_ZOOM_DESCRIPTION = (
    "First zoom of the raw (unclustered) icons — the transition zone's "
    "start (cluster_max_zoom + 1) in the seed, so the overlay's density "
    "grows monotonically with zoom: places at or above the "
    "importance_threshold in tile_extra_params are raw features from "
    "here, the rest stay in the server-side clusters (count > 1) until "
    "the zone ends. Keep the layer's importance gate opening at that "
    "same threshold."
)
_BAND_FILTER_DESCRIPTION = (
    "Filter of this band's icon layer: raw places only (count == 1), "
    "optionally restricted to or excluding kinds (category_identifier), "
    'plus the zoom × importance gate — [">=", ["get", "importance"], '
    '["step", ["zoom"], <zoom>, <min importance>, …]] (floored view '
    "zoom). A band without a gate binds the count filter alone. BESIDE the "
    "importance condition a band's filter MAY carry the DENSITY clause of "
    "openspec poi-density-rank — one top-level clause, "
    '[">=", ["coalesce", ["get", "isolation_m"], 3000], ["step", ["zoom"], '
    "T0, z1, T1, …, zN, 0]] (non-increasing thresholds in metres, the last "
    "stop = the band's all-raw zoom, zoom read only inside the step): needs "
    "tile_extra_fields ,isolation_m and an isolation_floor in "
    "tile_extra_params (the seed gate rejects the clause without them). "
    "Disabled in the seed until that change's flip."
)
#: ``<band>_plate_filter`` (POI presence) and ``raw_plate_filter`` (POI
#: overlays): what a selection plate and a prepared icon twin admit — the
#: icon filter without its zoom gate (:func:`ungated_filter`). Two facts
#: to state: the band split must stay (an opaque plate raised above the
#: icons that also matched the other band's places covered a selected
#: icon there) and the gate must not (a selected place rings at any
#: zoom).
_PLATE_FILTER_DESCRIPTION = (
    "Filter of this band's selection plate and icon twin: the band's icon "
    "filter (the ``_filter`` key of the same band) WITHOUT its "
    "zoom-dependent clauses — the raw-place count and the band's kinds "
    "stay, the zoom × importance gate goes. The plate is an opaque disc "
    "raised above the icons: matching the OTHER band's places it covered "
    "a selected icon there, so keep the band's kind split; and a selected "
    "place must ring at any zoom, so keep every zoom clause out. The seed "
    'binds the icon filter minus its gate, e.g. ["all", ["==", '
    '["get", "count"], 1], ["match", ["get", "category_identifier"], '
    '["health_and_emergency.hospital", …], True, False]].'
)
_RAW_PLATE_FILTER_DESCRIPTION = (
    "Filter of the selection plate's raw branch and of the icon twin: "
    "raw_filter WITHOUT its zoom-dependent clauses — raw places only "
    "(count == 1), no importance gate: a selected place rings and keeps "
    "its icon at any zoom, whatever its importance. Edit it together with "
    "raw_filter (the same count and kind clauses, the gate removed); the "
    "seed binds the plain count filter. Clusters (count > 1) are the "
    "plate's other branch and need no binding."
)
#: The presence template reads no label binding since 2026-12-27 (owner:
#: no presence names but the main rail/metro stations) — the keys stay
#: declared, optional, so rows bound before keep validating.
_INERT_LABEL_DESCRIPTION = (
    "Unused since 2026-12-27: the presence carries NO names (owner: none "
    "but the main rail/metro stations). Kept as an optional binding so rows "
    "bound before keep validating."
)

_PLACEMENT_DESCRIPTION = (
    "Where the basemap composes this band (MapLibre places the LAST "
    "layer of a style first and the first-placed symbol wins a "
    'collision): "keeper-band" — directly below the major place/peak '
    "labels, winning against every label below them (transit stations, "
    'hospitals, accommodations); "street-labels" — below the basemap\'s '
    "road labels, so street names win and the band fills the gaps "
    "(restaurants, practices, bus stops)."
)


#: ``bindings_schema`` per template (``basemaps.binding``: ``{key: {type,
#: default?, min?, max?, description?}}``; "optional" means "has a
#: default", ``default: null`` is type-less and a bound ``null`` removes
#: the node). Required keys carry the per-group facts the seed binds. The
#: zoom bindings are ``integer`` (review round 3, S5): the tile function
#: casts ``max_label_zoom`` and ``cluster_max_zoom`` ``::int``, so a
#: fractional value would fail every tile of the overlay (the label step
#: takes whole zooms as well) — ``number`` let ``12.5`` pass every gate.
STYLE_TEMPLATE_SCHEMAS: dict[tuple[str, str], dict[str, dict[str, Any]]] = {
    (POI_OVERLAY_TEMPLATE, "full"): {
        "category_tree": {
            "type": "string",
            "description": (
                "Category subtree the tiles are filtered by "
                "(``category_tree=`` of the geoplaces tile URL)"
            ),
        },
        "sprite_collection": {
            "type": "string",
            "description": (
                "Sprite pack collection of the group (``/sdf_sprite/<collection>``)"
            ),
        },
        "icon_root": {
            "type": "string",
            "description": (
                "Sprite id of the group's pack — the style's sprite entry id "
                "and the prefix of every icon name (``wd-sdf-<group>``)"
            ),
        },
        "cluster_max_zoom": {
            "type": "integer",
            "min": 0,
            "max": 18,
            "description": (
                "Server-side clustering ceiling of the tile URL (with "
                "importance_threshold 101 the places stay clustered through "
                "raw_min_zoom − 1)"
            ),
        },
        "max_label_zoom": {
            "type": "integer",
            "min": 0,
            "max": 24,
            "description": (
                "Zoom the tile URL carries names from and the label step turns on"
            ),
        },
        "tile_extra_params": {
            "type": "string",
            "default": "",
            "description": _TILE_EXTRA_PARAMS_DESCRIPTION,
        },
        "tile_extra_fields": {
            "type": "string",
            "default": "",
            "description": _TILE_EXTRA_FIELDS_DESCRIPTION,
        },
        "sort_key": {
            "type": "json",
            "default": _poi_sort_key(),
            "description": _SORT_KEY_DESCRIPTION,
        },
        "raw_filter": {
            "type": "json",
            "default": deepcopy(POI_RAW_COUNT_FILTER),
            "description": _RAW_FILTER_DESCRIPTION,
        },
        "raw_plate_filter": {
            "type": "json",
            "default": deepcopy(POI_RAW_COUNT_FILTER),
            "description": _RAW_PLATE_FILTER_DESCRIPTION,
        },
        "raw_min_zoom": {
            "type": "integer",
            "min": 0,
            "max": 24,
            "description": _RAW_MIN_ZOOM_DESCRIPTION,
        },
        "icon_overlap": {
            "type": "string",
            "default": None,
            "description": (
                "Optional ``icon-overlap`` of the RAW layer (e.g. "
                '"always"); null removes the property (MapLibre declutters). '
                "The cluster layer always draws, unbindable"
            ),
        },
        "icon_ignore_placement": {
            "type": "boolean",
            "default": None,
            "description": (
                "Optional ``icon-ignore-placement`` of the RAW layer (true: "
                "icons never evict basemap labels); null removes the property"
            ),
        },
    },
    (POI_OVERLAY_TEMPLATE, "subset"): {
        "category_tree": {
            "type": "string",
            "description": (
                "Category subtree the tiles are filtered by "
                "(``category_tree=`` of the geoplaces tile URL)"
            ),
        },
        "sprite_collection": {
            "type": "string",
            "description": (
                "Sprite pack collection of the group (``/sprite/<collection>`` — "
                "the regular, non-SDF pack)"
            ),
        },
        "icon_root": {
            "type": "string",
            "description": (
                "Sprite id of the group's pack — the style's sprite entry id "
                "and the prefix of the icon name (``wd-<group>``)"
            ),
        },
        "cluster_max_zoom": {
            "type": "integer",
            "min": 0,
            "max": 18,
            "description": (
                "Server-side clustering ceiling of the tile URL (the "
                "transition zone above it graduates high-importance places raw)"
            ),
        },
        "max_label_zoom": {
            "type": "integer",
            "min": 0,
            "max": 24,
            "description": (
                "Zoom the tile URL carries names from (the subset twin draws no text)"
            ),
        },
        "tile_extra_params": {
            "type": "string",
            "default": "",
            "description": _TILE_EXTRA_PARAMS_DESCRIPTION,
        },
        # the subset twin requests the same tiles as the full row: the
        # extra-fields binding rides its URL template too (empty in the seed)
        "tile_extra_fields": {
            "type": "string",
            "default": "",
            "description": _TILE_EXTRA_FIELDS_DESCRIPTION,
        },
        "raw_min_zoom": {
            "type": "integer",
            "min": 0,
            "max": 24,
            "description": _RAW_MIN_ZOOM_DESCRIPTION,
        },
    },
    (POI_PRESENCE_TEMPLATE, "full"): {
        "family": {
            "type": "string",
            "description": (
                "The overlay family (group slug): source ``wd-basemap-<family>``, "
                "layer ids ``wd-basemap-<family>-*`` (the always-replace "
                "namespace the frontend hides while the overlay is on) and the "
                "sprite id ``wd-sdf-<family>``"
            ),
        },
        "sprite_collection": {
            "type": "string",
            "description": (
                "Sprite pack collection of the family (``/sdf_sprite/<collection>`` — "
                "the overlay's pack, under the overlay's sprite id)"
            ),
        },
        # The label bindings are INERT since 2026-12-27 (owner: no presence
        # names but the main stations) — optional with the former defaults,
        # so rows bound before keep validating; the template reads none.
        "label_min_zoom": {
            "type": "integer",
            "min": 0,
            "max": 24,
            "default": NO_LABEL_ZOOM,
            "description": _INERT_LABEL_DESCRIPTION,
        },
        "label_later_zoom": {
            "type": "integer",
            "min": 0,
            "max": 24,
            "default": 24,
            "description": _INERT_LABEL_DESCRIPTION,
        },
        "primary_label_min_importance": {
            "type": "integer",
            "min": 0,
            "max": 100,
            "default": 0,
            "description": _INERT_LABEL_DESCRIPTION,
        },
        "minor_label_min_importance": {
            "type": "integer",
            "min": 0,
            "max": 100,
            "default": 0,
            "description": _INERT_LABEL_DESCRIPTION,
        },
        "primary_label_early_zoom": {
            "type": "integer",
            "min": 0,
            "max": 24,
            "default": 0,
            "description": _INERT_LABEL_DESCRIPTION,
        },
        "primary_label_early_filter": {
            "type": "json",
            "default": deepcopy(MATCHES_NOTHING),
            "description": _INERT_LABEL_DESCRIPTION,
        },
        "minor_label_early_zoom": {
            "type": "integer",
            "min": 0,
            "max": 24,
            "default": 0,
            "description": _INERT_LABEL_DESCRIPTION,
        },
        "minor_label_early_filter": {
            "type": "json",
            "default": deepcopy(MATCHES_NOTHING),
            "description": _INERT_LABEL_DESCRIPTION,
        },
        "sort_key": {
            "type": "json",
            "default": _poi_sort_key(),
            "description": (
                "symbol-sort-key of both bands' icon layers — the overlay's "
                "value (the two rows share the sort order). " + _SORT_KEY_DESCRIPTION
            ),
        },
        "primary_filter": {
            "type": "json",
            "default": deepcopy(POI_RAW_COUNT_FILTER),
            "description": _BAND_FILTER_DESCRIPTION,
        },
        "primary_plate_filter": {
            "type": "json",
            "default": deepcopy(POI_RAW_COUNT_FILTER),
            "description": _PLATE_FILTER_DESCRIPTION,
        },
        "primary_placement": {
            "type": "string",
            "default": PLACEMENT_KEEPER_BAND,
            "description": _PLACEMENT_DESCRIPTION,
        },
        "minor_filter": {
            "type": "json",
            "default": deepcopy(MATCHES_NOTHING),
            "description": (
                "Filter of the MINOR band's icon layer — a family without a "
                "minor band binds a filter that matches nothing. "
                + _BAND_FILTER_DESCRIPTION
            ),
        },
        "minor_plate_filter": {
            "type": "json",
            "default": deepcopy(MATCHES_NOTHING),
            "description": (
                "Filter of the MINOR band's selection plate and icon twin — a "
                "family without a minor band binds a filter that matches "
                "nothing (the template always carries the plate). "
                + _PLATE_FILTER_DESCRIPTION
            ),
        },
        "minor_placement": {
            "type": "string",
            "default": PLACEMENT_STREET_LABELS,
            "description": _PLACEMENT_DESCRIPTION,
        },
        "minor_min_zoom": {
            "type": "integer",
            "min": 0,
            "max": 24,
            "description": "First zoom of the minor band's icons.",
        },
        "minor_label_min_zoom": {
            "type": "integer",
            "min": 0,
            "max": 24,
            "default": NO_LABEL_ZOOM,
            "description": _INERT_LABEL_DESCRIPTION,
        },
        "minor_label_later_zoom": {
            "type": "integer",
            "min": 0,
            "max": 24,
            "default": 24,
            "description": _INERT_LABEL_DESCRIPTION,
        },
        # the tile URL's bindings — the SAME keys and values as the overlay's,
        # so presence and overlay request identical tiles
        "category_tree": {
            "type": "string",
            "description": (
                "Category subtree the tiles are filtered by "
                "(``category_tree=`` of the geoplaces tile URL) — the overlay's value"
            ),
        },
        "cluster_max_zoom": {
            "type": "integer",
            "min": 0,
            "max": 18,
            "description": (
                "Server-side clustering ceiling of the tile URL — the overlay's value"
            ),
        },
        "max_label_zoom": {
            "type": "integer",
            "min": 0,
            "max": 24,
            "description": (
                "Zoom the tile URL carries names from — the overlay's value"
            ),
        },
        "tile_extra_params": {
            "type": "string",
            "default": "",
            "description": _TILE_EXTRA_PARAMS_DESCRIPTION,
        },
        "tile_extra_fields": {
            "type": "string",
            "default": "",
            "description": _TILE_EXTRA_FIELDS_DESCRIPTION,
        },
    },
}


# ── Transport stops overlay (Transitland vector tiles via Martin) ────

#: The Martin source id (``passthrough.sources`` in
#: ``tile_server/config/martin.yaml``): Martin proxies the Transitland
#: v2 stops tileset, injects the ``apikey`` header server-side (the
#: key NEVER reaches clients — no token in any served URL), converts
#: MVT→MLT at serve time and answers with a 4-day stale-while-revalidate
#: Cache-Control. Upstream schema
#: (https://www.transit.land/documentation/vector-tiles): source-layer
#: ``stops``, z0–z14 (below z12 a shrinking stop sample — server-side
#: density control replaces the old client-side clustering), attributes
#: ``stop_name``, ``location_type`` (0 stop/platform, 1 station,
#: 2 entrance, 3 generic node, 4 boarding area) and ``route_types_basic``
#: — the basic GTFS route types served as a JSON string, e.g.
#: ``"[2, 3]"`` (rail + bus).
TRANSPORT_SOURCE_ID = "transitland_stops"

#: GTFS basic route type → ``transport`` category child — the tree the
#: legend and the filter resolve from, and the rows whose ``color`` the
#: seed bakes into the paint (see :func:`transport_style`). ALL TEN
#: basic GTFS types are covered — exactly what Transitland's
#: ``route_types_basic`` can carry (0 tram, 1 subway/metro, 2 rail,
#: 3 bus, 4 ferry, 5 cable tram, 6 aerial lift, 7 funicular,
#: 11 trolleybus, 12 monorail — extended codes like 700 arrive reduced
#: to these). This code-side table is the AUTHORITATIVE fast path (no
#: DB round-trip); ``categories.0022`` mirrors the same pairing into
#: each mode child's ``extra`` (``gtfs_route_type``) as data-side
#: documentation — parity is test-pinned. Paint priority is
#: rarest/most infrastructural mode first:
#: a multi-mode interchange reads as its most defining mode (rail >
#: tram > metro > lifts > ferry > trolleybus > bus — the spiritual
#: successor of the old BAV layer's train-before-bus rule). Category-less
#: stops (``route_types_basic`` absent or empty) fall through to the
#: neutral ``other`` color.
TRANSPORT_MODES: tuple[tuple[str, int], ...] = (
    ("rail", 2),
    ("tram", 0),
    ("metro", 1),
    ("monorail", 12),
    ("funicular", 7),
    ("gondola", 6),
    ("cablecar", 5),
    ("ferry", 4),
    ("trolleybus", 11),
    ("bus", 3),
)

#: Seed-time fallback palette (map_seed overlays the live category
#: rows' ``color`` values; this covers fresh installs before the
#: categories migration ran). "other" deliberately has no category —
#: it is the uncategorized remainder, not a legend entry.
#: Owner decision 2026-11-12: values mirror the transport iconpilot
#: pack's main colors (migration categories.0026) — keep in sync.
TRANSPORT_FALLBACK_COLORS: dict[str, str] = {
    "rail": "#4a5359",
    "tram": "#35495d",
    "metro": "#0b5ea6",
    "monorail": "#35495d",
    "funicular": "#4b7285",
    "gondola": "#27703c",
    "cablecar": "#27703c",
    "ferry": "#14618d",
    "trolleybus": "#475a99",
    "bus": "#475a99",
    "other": "#6D6D6C",
}


def _route_type_conditions(basic_type: int, *, subset: bool) -> list[list[Any]]:
    """Boolean expressions: the stop's ``route_types_basic`` JSON string
    carries the given basic GTFS type — OR them (``["any", *conds]``).

    Transitland serializes the sorted distinct codes in its MVT as
    ``"[0, 3]"`` (comma-space separated — MVT properties cannot carry
    arrays). Martin's serve-time MVT→MLT conversion re-encodes such a
    value as a JSON feature and MapLibre hands the client
    ``JSON.stringify`` of it — ``\"[0,3]\"``: QUOTED, no spaces (seen
    through ``querySourceFeatures`` on the staging MLT tile, 2026-12-24;
    the four space-bearing needles of the earlier form never matched a
    multi-mode stop, so an interchange fell through to the generic icon
    and the "other" color). Membership is substring-position based,
    exact by construction on both serializations — every needle ends on
    a delimiter right after the code, so metro (1) never matches
    trolleybus (11) or monorail (12):

    * ``"[<c>]"`` — the only mode (both serializations);
    * ``"[<c>, "`` / ``"[<c>,"`` — first of several (MVT / MLT);
    * ``", <c>, "`` / ``",<c>,"`` — in the middle (MVT / MLT);
    * ``", <c>]"`` / ``",<c>]"`` — last of several (MVT / MLT).

    Seven ``in`` checks on the raw property — ``case``/``in``/``get``
    only, so the SUBSET whitelist admits them and the full profile uses
    the same list (it used to normalize once via ``let``/``var``; the
    normalization assumed the MVT form). Type note: a non-string
    ``route_types_basic`` (number, boolean) matches nothing and quietly
    falls through to the neutral fallback.
    """
    del subset  # one needle list for both profiles (kept for call sites)
    haystack: list[Any] = ["get", "route_types_basic"]
    return [
        ["in", needle, haystack]
        for needle in (
            f"[{basic_type}]",
            f"[{basic_type}, ",
            f"[{basic_type},",
            f", {basic_type}, ",
            f",{basic_type},",
            f", {basic_type}]",
            f",{basic_type}]",
        )
    ]


def _route_type_case(
    outputs: dict[str, Any],
    fallback: Any,
    *,
    subset: bool,
) -> list[Any]:
    """Flat first-match case chain: TRANSPORT_MODES priority → output.

    The old nested shape (``case`` inside ``case``) is folded flat —
    a mode's conditions sit contiguous, so the first match still picks
    the same mode in the same priority order. ``subset`` is kept for
    call-site stability: both profiles share the raw needles since
    2026-12-24 (see :func:`_route_type_conditions`).
    """
    del subset  # one form for both profiles
    expr: list[Any] = ["case"]
    for slug, basic_type in TRANSPORT_MODES:
        expr.append(["any", *_route_type_conditions(basic_type, subset=True)])
        expr.append(outputs[slug])
    expr.append(fallback)
    return expr


def _transport_color_expr(colors: dict[str, str], *, subset: bool = False) -> list[Any]:
    """Case chain: the stop's dominant mode color (TRANSPORT_MODES
    priority order, neutral fallback last).

    Colors arrive resolved (DB category rows ∪ fallback): the legend is
    category-driven and reads the same rows at serve time, so map and
    legend cannot drift apart at seed time.
    """
    return _route_type_case(
        {slug: colors[slug] for slug, _ in TRANSPORT_MODES},
        colors["other"],
        subset=subset,
    )


#: Zoom-dependent parent-station handling (owner decision 2026-10-30):
#: a stop GROUP is a parent station (``location_type`` 1, the named
#: stop area, e.g. "Liebefeld, Neuhausplatz") plus its boarding
#: platforms (``location_type`` 0, each carrying a ``parent_station``
#: link up — shown as 3 icons for 2 bus stops before this). Zoomed OUT
#: one marker per group is wanted → stations + standalone (parentless)
#: stops; zoomed IN the physical positions are wanted → platforms
#: only (the parent would sit redundantly mid-road between them).
#: Entrances (2), generic nodes (3) and boarding areas (4) never show.
#:
#: Circles (z11–z13.99): station OR standalone stop — parented
#: platforms are represented by their station at these zooms. A
#: case-folded OR (``any`` is not in the subset whitelist).
_TRANSPORT_CIRCLE_FILTER: list[Any] = [
    "case",
    ["==", ["get", "location_type"], 1],
    True,
    ["!", ["has", "parent_station"]],
    True,
    False,
]

#: Icons DETAIL band (z17+): boarding positions only. Stations
#: vanish here by design; a station modeled WITHOUT platforms (rare —
#: feeds model boarding positions explicitly) would drop out above
#: z17 — accepted, documented trade-off.
_TRANSPORT_ICON_FILTER: list[Any] = ["==", ["get", "location_type"], 0]

#: Mono sprite icons for the z14+ symbol layer (whole literal names).
#: The sprite id is UNIQUE PER LAYER on purpose (``wd-transport``, in
#: the ``wd``/``wd-sdf`` naming family): a shared id would collide on
#: the frontend — sprites are added once per id and the first URL wins,
#: so a late-arriving pack under a shared id never loads (the huts'
#: ``wd`` pack is already present at boot; the transport icons
#: silently resolved to nothing and stops vanished at z14+). A unique
#: id makes this overlay's pack load independently, no union merge
#: needed. Icon names are the category's tree path below ``map``
#: (``<domain>.<group>.<kind>`` — martin_sync derives them from the
#: live tree; transport is its own domain: ``transport.transport.*``).
#: Only modes whose category tree actually carries a symbol get their
#: own icon; everything else — the lifts (cablecar, gondola,
#: funicular), trolleybus, monorail and unmatched stops — falls back to
#: the group's own silhouette.
TRANSPORT_SPRITE_ID = "wd-transport"

TRANSPORT_ICONS: dict[str, str] = {
    "rail": "wd-transport:mono/transport.transport.rail",
    "tram": "wd-transport:mono/transport.transport.tram",
    "metro": "wd-transport:mono/transport.transport.metro",
    "ferry": "wd-transport:mono/transport.transport.ferry",
    "bus": "wd-transport:mono/transport.transport.bus",
}
TRANSPORT_ICON_FALLBACK = "wd-transport:mono/transport.transport"

#: Route-type → PRIMITIVE marker (every kind carries one — aliases
#: resolve). The zoomed-out band shows these instead of anonymous dots:
#: the mode reads as a shape (rail portrait, road capsule, water hull,
#: air delta) long before the mono glyphs take over at z14.
TRANSPORT_PRIMITIVES: dict[str, str] = {
    "rail": "wd-transport:primitive/transport.transport.rail",
    "tram": "wd-transport:primitive/transport.transport.tram",
    "metro": "wd-transport:primitive/transport.transport.metro",
    "funicular": "wd-transport:primitive/transport.transport.funicular",
    "gondola": "wd-transport:primitive/transport.transport.gondola",
    "cablecar": "wd-transport:primitive/transport.transport.cablecar",
    "ferry": "wd-transport:primitive/transport.transport.ferry",
    "trolleybus": "wd-transport:primitive/transport.transport.trolleybus",
    "monorail": "wd-transport:primitive/transport.transport.monorail",
    "bus": "wd-transport:primitive/transport.transport.bus",
}
TRANSPORT_PRIMITIVE_FALLBACK = "wd-transport:primitive/transport.transport"

#: Collision priority (FULL only — symbol-sort-key is not in the subset
#: layout whitelist): stations first, plain stops after — a station's
#: marker wins the box when two would cover each other.
_TRANSPORT_SORT_KEY: list[Any] = [
    "case",
    ["==", ["get", "location_type"], 1],
    0,
    1,
]

#: Importance proxy (FULL only — ``length`` is not subset-whitelisted):
#: Transitland carries no importance field, but every stop carries its
#: route onestop ids as a serialized list — its STRING LENGTH grows
#: monotonically with route count. >50 chars ≈ 3+ routes ≈ a major
#: interchange (owner decision 2026-11-17).
_TRANSPORT_IMPORTANT: list[Any] = [
    ">",
    ["length", ["get", "route_onestop_ids"]],
    50,
]


def _transport_style_base(colors: dict[str, str] | None = None) -> dict[str, Any]:
    """The transport-stops SUBSET twin: the leaflet-renderable document.

    Plain (non-SDF) sprite icons — the fallback renderer cannot tint,
    so the mono silhouettes render in their sheet color (black on the
    white halo-less background). No feature-state, no halo paints:
    everything here must stay inside the subset whitelist.

    ``colors`` overlays :data:`TRANSPORT_FALLBACK_COLORS` (map_seed passes
    the live ``transport`` category rows' colors). One vector source —
    the Martin passthrough proxy of the Transitland stops tileset — MLT
    URL space + ``encoding: mlt`` (pairing contract: a ``.mlt`` tiles
    template always ships with the marker), z11–z14 with client-side
    overzoom beyond; nothing renders below z11 (owner decision: the
    overlay is a close-up aid, not a country-scale wash).

    THREE zoom bands over stops and stations only (``location_type``
    0/1 — entrances, generic nodes and boarding areas stay off the
    map), one icon per stop GROUP until detail zoom:

    * z11–z13.99: SMALL category-colored circles (``maxzoom`` 14 is
      exclusive — the icon bands take over exactly at z14), stations
      one notch larger than plain stops; stations + standalone stops
      only (parented platforms hide behind their station);
    * z14–z16.99: mono category icons, STILL one per stop group
      (stations + standalone — the same filter as the circles; owner
      decision 2026-10-30: neighborhood views stay decluttered);
    * z17+: platform detail — boarding positions only, the parent
      drops out exactly where its platforms take over.

    Icons come from the Martin sprite pack (``/sprite/transport``
    under the overlay's OWN sprite id ``wd-transport`` — unique per
    layer so the pack always loads, independent of sprite-id
    collisions) — per-mode where the tree has a symbol, the group's
    own ``mono/transport.transport`` silhouette for the rest.

    Deliberately subset-clean end to end: the icon-image case chain
    returns whole literal sprite names — ``concat`` is not in the
    subset whitelist — and no full-only paint (halo, feature-state)
    appears anywhere. :func:`transport_style` upgrades this base into
    the full-profile document.
    """
    palette = {**TRANSPORT_FALLBACK_COLORS, **(colors or {})}
    # The twin itself paints no colors anymore: non-SDF icons ignore
    # icon-color, and the tinted circle band became the primitives
    # band (2026-11-17). ``colors`` stays in the signature for
    # call-site stability (map_seed passes the live palette through to
    # :func:`transport_style`); the full document owns every tint.
    _ = palette

    icon_image: list[Any] = ["case"]
    for slug, basic_type in TRANSPORT_MODES:
        icon = TRANSPORT_ICONS.get(slug, TRANSPORT_ICON_FALLBACK)
        for cond in _route_type_conditions(basic_type, subset=True):
            icon_image += [cond, icon]
    icon_image.append(TRANSPORT_ICON_FALLBACK)

    primitive_image: list[Any] = ["case"]
    for slug, basic_type in TRANSPORT_MODES:
        for cond in _route_type_conditions(basic_type, subset=True):
            primitive_image += [
                cond,
                TRANSPORT_PRIMITIVES[slug],
            ]
    primitive_image.append(TRANSPORT_PRIMITIVE_FALLBACK)

    return {
        "version": 8,
        "name": "transport-stops",
        "sources": {
            TRANSPORT_SOURCE_ID: {
                "type": "vector",
                # Inline tiles (not the TileJSON link) like wd-huts: the
                # URL self-manages no cache key and Martin's TileJSON
                # would build its own tiles list anyway. The {{env:…}}
                # token resolves to the tile-router origin at serve time.
                "tiles": [
                    "{{env:MARTIN_TILE_URL}}/"
                    + TRANSPORT_SOURCE_ID
                    + "/{z}/{x}/{y}.mlt"
                ],
                "encoding": "mlt",
                # z11 = the overlay floor (nothing renders below);
                # upstream serves to z14 — deeper zooms overzoom
                # client-side, no further requests.
                "minzoom": 11,
                "maxzoom": 14,
            },
        },
        "sprite": [
            # Martin serves the DB-synced category sprite pack under the
            # overlay's OWN id (unique per layer — see TRANSPORT_ICONS:
            # frontend sprite ids are add-once, a shared id would let a
            # first-added pack shadow this one and the icons would
            # silently resolve to nothing).
            {
                "id": TRANSPORT_SPRITE_ID,
                "url": "{{env:MARTIN_TILE_URL}}/sprite/transport",
            },
        ],
        "glyphs": GLYPHS,
        "layers": [
            {
                # zoomed-out band: PRIMITIVE mode markers — the mode
                # reads as a shape (rail/road/water/air family) instead
                # of an anonymous colored dot. One marker per stop
                # GROUP (stations + standalone; parented platforms hide
                # behind their station — see _TRANSPORT_CIRCLE_FILTER).
                # icon-allow-overlap stays OFF (default): the collision
                # engine hides a losing marker instead of stacking two
                # on top of each other (owner 2026-11-17).
                "//#id": "z11-14 band: one mode-SHAPED marker per stop group (rail portrait, road capsule) - the mode reads as a shape long before mono glyphs take over at z14",
                "id": "transport-stops-primitives",
                "type": "symbol",
                "source": TRANSPORT_SOURCE_ID,
                "source-layer": "stops",
                "minzoom": 11,
                # exclusive: at z14 the mono icons take over
                "maxzoom": 14,
                "filter": _TRANSPORT_CIRCLE_FILTER,
                "layout": {
                    "icon-image": primitive_image,
                    "icon-size": [
                        "interpolate",
                        ["linear"],
                        ["zoom"],
                        11,
                        0.14,
                        13,
                        0.22,
                    ],
                },
            },
            {
                # STATIONS get their mono glyph EARLY (z13, one zoom
                # before the regular band) — interchanges stay
                # recognizable while plain stops are still primitives.
                # Stations only (location_type 1); the FULL profile
                # additionally lowers this to z12 for route-rich
                # interchanges (importance proxy).
                "//#id": "Stations get their mono glyph a zoom EARLY (z13) so interchanges stay recognizable while plain stops are still primitives",
                "id": "transport-stops-icons-stations",
                "type": "symbol",
                "source": TRANSPORT_SOURCE_ID,
                "source-layer": "stops",
                "minzoom": 13,
                "maxzoom": 14,
                "filter": ["==", ["get", "location_type"], 1],
                "layout": {
                    "icon-image": icon_image,
                    "icon-size": [
                        "interpolate",
                        ["linear"],
                        ["zoom"],
                        13,
                        0.33,
                        14,
                        0.435,
                    ],
                },
            },
            {
                # stop-name labels for the NEIGHBORHOOD band, from
                # mid-band (z15). A SEPARATE text-only layer (Opus
                # review): text on the icon layer couples placement —
                # a colliding label would hide its icon too, and
                # text-optional/text-allow-overlap are not
                # subset-whitelisted. The label layer sits BEFORE its
                # icon band: MapLibre's cross-layer collision lets the
                # LATER layer claim the space (verified empirically —
                # labels after the icons blanked the whole icon band),
                # so icons place first and labels yield where they
                # would cover an icon.
                "//#id": "Stop names from z15 - text-ONLY layer placed BEFORE the icon band (MapLibre cross-layer collision: the later layer claims the space, labels must yield to icons)",
                "id": "transport-stops-labels",
                "type": "symbol",
                "source": TRANSPORT_SOURCE_ID,
                "source-layer": "stops",
                "minzoom": 15,
                "maxzoom": 17,
                "filter": _TRANSPORT_CIRCLE_FILTER,
                "layout": {
                    "text-field": ["get", "stop_name"],
                    "text-font": [
                        "Barlow Semi Condensed SemiBold",
                        "Noto Sans Bold",
                    ],
                    "text-size": [
                        "interpolate",
                        ["linear"],
                        ["zoom"],
                        15,
                        10,
                        16,
                        12,
                    ],
                    "text-anchor": "top",
                    "text-offset": [0, 0.85],
                },
                "paint": {
                    "text-color": "#22303c",
                    "text-halo-color": "#ffffff",
                    "text-halo-width": 1.4,
                },
            },
            {
                # neighborhood icon band: STILL one icon per stop group
                # (same filter as the primitives) — decluttered until the
                # detail band takes over at z17 (exclusive maxzoom);
                # collision-active (no allow-overlap): the loser hides.
                "//#id": "z14-17 neighborhood band: one mono icon per stop group, collision-active (the loser hides instead of stacking)",
                "id": "transport-stops-icons",
                "type": "symbol",
                "source": TRANSPORT_SOURCE_ID,
                "source-layer": "stops",
                "minzoom": 14,
                "maxzoom": 17,
                "filter": _TRANSPORT_CIRCLE_FILTER,
                "layout": {
                    "icon-image": icon_image,
                    "icon-size": _size_ladder(_OVERLAY_ICON_SIZE_STOPS),
                },
            },
            {
                # boarding-position names — the payoff of z17+. Same
                # text-only layering rationale as the neighborhood
                # labels: BEFORE the detail icon band (later layer
                # claims collision space), detail icons stay
                # overlap-allowed, the labels declutter.
                "//#id": "z17+ boarding-position names - same text-before-icons collision rationale as the neighborhood labels",
                "id": "transport-stops-labels-detail",
                "type": "symbol",
                "source": TRANSPORT_SOURCE_ID,
                "source-layer": "stops",
                "minzoom": 17,
                "filter": _TRANSPORT_ICON_FILTER,
                "layout": {
                    "text-field": ["get", "stop_name"],
                    "text-font": [
                        "Barlow Semi Condensed SemiBold",
                        "Noto Sans Bold",
                    ],
                    "text-size": [
                        "interpolate",
                        ["linear"],
                        ["zoom"],
                        17,
                        12,
                        19,
                        14,
                    ],
                    "text-anchor": "top",
                    "text-offset": [0, 0.9],
                },
                "paint": {
                    "text-color": "#22303c",
                    "text-halo-color": "#ffffff",
                    "text-halo-width": 1.6,
                },
            },
            {
                # detail band: boarding positions only — the parent
                # drops out exactly where its platforms take over.
                # Platforms legitimately cluster millimetres apart, so
                # this band stays overlap-allowed (hiding them would
                # defeat the detail view).
                "//#id": "z17+ platform detail: the parent station drops out exactly where its platforms take over; overlap-allowed (platforms legitimately cluster millimetres apart)",
                "id": "transport-stops-icons-detail",
                "type": "symbol",
                "source": TRANSPORT_SOURCE_ID,
                "source-layer": "stops",
                "minzoom": 17,
                "filter": _TRANSPORT_ICON_FILTER,
                "layout": {
                    # whole literal sprite names per mode (case chain) —
                    # concat is not subset-whitelisted; unmapped modes
                    # fall to the generic root silhouette
                    "icon-image": icon_image,
                    "icon-size": [
                        "interpolate",
                        ["linear"],
                        ["zoom"],
                        17,
                        0.565,
                        19,
                        0.65,
                    ],
                    "icon-allow-overlap": True,
                    "icon-ignore-placement": True,  # never evict basemap labels
                },
            },
        ],
    }


#: Module-level default (fallback palette) — tests import this; the
#: seed re-builds the document from the live category colors.
TRANSPORT_STYLE_SUBSET: dict[str, Any] = _transport_style_base()


def transport_style(colors: dict[str, str] | None = None) -> dict[str, Any]:
    """The transport-stops FULL overlay: the hut/accommodation look.

    :func:`_transport_style_base` upgraded in place (owner decision
    2026-11-15, mirroring the accommodations overlay):

    * the sprite pack switches to Martin's **SDF** variant
      (``/sdf_sprite/transport``) — signed-distance-field icons the
      renderer can tint per feature at runtime (non-SDF icons ignore
      ``icon-color`` entirely and render in their sheet color — the
      black-icons incident);
    * both icon bands paint ``icon-color`` with the stop's dominant
      MODE color (the same ``_transport_color_expr`` case chain the
      z11–z14 circles use) over the standard white halo ladder
      (``icon-halo-blur`` 0 — a crisp outline, not a glow);
    * the halo stays white in every state; hover shows the white plate
      with a NEUTRAL dark ring (:func:`_hover_plate`, a layer of its own
      below the icons — owner 2026-12-24: recolouring the halo made the
      icon look "fat"), no size change;
    * selection shows the white plate + ring under the icon
      (``feature-state selected``; the ring is a FIXED accent —
      :data:`_TRANSPORT_SELECTED_RING`, never the mode color, so
      active cannot be mistaken for a bigger hover; both opacities
      gated so nothing renders unselected; the 2026-11-07
      blue-ring-storm lesson) — and each plate has its icon twin
      (:func:`_selected_icon_twin`, filtered on ``onestop_id``): the
      pair the frontend raises to the top of the style for a selected
      stop.
    """
    palette = {**TRANSPORT_FALLBACK_COLORS, **(colors or {})}
    doc = _transport_style_base(palette)

    # FULL-only: swap the subset-safe four-needle icon ladders for
    # the let/var single-needle form (one normalized haystack, one
    # membership check per mode). The subset twin and the basemap
    # block keep the four-needle case — let/concat/slice/to-string
    # are outside the subset whitelist.
    full_icon_image = _route_type_case(
        {
            slug: TRANSPORT_ICONS.get(slug, TRANSPORT_ICON_FALLBACK)
            for slug, _ in TRANSPORT_MODES
        },
        TRANSPORT_ICON_FALLBACK,
        subset=False,
    )
    # No primitive band (owner decision 2026-12-07): the far-zoom band
    # draws the same mode glyphs as the near bands, just smaller.
    icon_swaps = {
        "transport-stops-primitives": full_icon_image,
        "transport-stops-icons-stations": full_icon_image,
        "transport-stops-icons": full_icon_image,
        "transport-stops-icons-detail": full_icon_image,
    }
    for layer in doc["layers"]:
        if layer["id"] in icon_swaps:
            layer["layout"]["icon-image"] = deepcopy(icon_swaps[layer["id"]])

    # feature-state (hover/selection) needs a stable per-feature id —
    # promote the Transitland stable key (the #452 lesson: numeric ids
    # churn between feed versions; #453 removed it when nothing used
    # ids — this style uses them again). Subset-forbidden: full-only.
    doc["sources"][TRANSPORT_SOURCE_ID]["promoteId"] = "onestop_id"

    # SDF pack: same martin sprite dir, SDF-encoded sheet
    doc["sprite"] = [
        {
            "id": TRANSPORT_SPRITE_ID,
            "url": "{{env:MARTIN_TILE_URL}}/sdf_sprite/transport",
        }
    ]

    mode_color = _transport_color_expr(palette)
    icon_paint: dict[str, Any] = {
        "icon-color": mode_color,
        "icon-halo-color": _HALO_DEFAULT_COLOR,
        "icon-halo-width": _size_ladder(_AMENITY_HALO_STOPS),
        "icon-halo-blur": 0,
    }

    def _selected_plate(
        layer_id: str, minzoom: int, maxzoom: int | None, filt: list[Any]
    ) -> dict[str, Any]:
        plate: dict[str, Any] = {
            # SELECTION PLATE — white plate, accent ring when selected,
            # neutral ring when only hovered (both opacities gated
            # separately — circle-opacity does not gate the stroke).
            "//#id": "Selection plate: white circle + FIXED-accent ring, opacity-gated on feature-state selected — the ring never takes the mode color (active must not read as a bigger hover)",
            "id": layer_id,
            "type": "circle",
            "source": TRANSPORT_SOURCE_ID,
            "source-layer": "stops",
            "minzoom": minzoom,
            "filter": filt,
            "paint": {
                "circle-color": "#ffffff",
                "circle-opacity": _selected_opacity(),
                "circle-stroke-opacity": _selected_opacity(),
                "circle-stroke-color": _TRANSPORT_SELECTED_RING,
                "circle-stroke-width": _ring_width_ladder((14, 1.5, 19, 2.5)),
                "circle-radius": [
                    "interpolate",
                    ["linear"],
                    ["zoom"],
                    *_glyph_plate_radius(_OVERLAY_ICON_SIZE_STOPS),
                ],
            },
        }
        if maxzoom is not None:
            plate["maxzoom"] = maxzoom
        return plate

    def _plate_and_twin(
        layer_id: str,
        minzoom: int,
        maxzoom: int | None,
        filt: list[Any],
        icon_layer: dict[str, Any],
    ) -> list[dict[str, Any]]:
        """A selection plate and, right after it, the icon twin of the
        band it plates (``icon_layer`` — its paint must already be the
        full one: the twin copies the icon-color expression and the halo
        ladder). The twin takes the plate's zoom range, so exactly one
        transport twin can draw at any zoom."""
        plate = _selected_plate(layer_id, minzoom, maxzoom, filt)
        twin = _selected_icon_twin(
            plate=plate,
            icon_layer=icon_layer,
            id_property=ONESTOP_ID_PROPERTY,
        )
        return [_hover_plate(plate, icon_layer), plate, twin]

    layers: list[dict[str, Any]] = []
    for layer in doc["layers"]:
        if layer["id"] == "transport-stops-primitives":
            # tinted SDF primitives + collision priority (full-only:
            # symbol-sort-key is not subset-whitelisted)
            layer["paint"] = {
                **deepcopy(layer.get("paint", {})),
                **deepcopy(icon_paint),
            }
            layer["layout"]["symbol-sort-key"] = deepcopy(_TRANSPORT_SORT_KEY)
        elif layer["id"] == "transport-stops-icons-stations":
            # keep ALL stations at z13 (base) — the FULL profile adds a
            # SEPARATE layer for route-rich interchanges at z12 (Opus
            # review: replacing the filter here dropped ordinary
            # stations' z13 glyph in the full profile)
            layer["paint"] = {
                **deepcopy(layer.get("paint", {})),
                **deepcopy(icon_paint),
            }
            layer["layout"]["symbol-sort-key"] = deepcopy(_TRANSPORT_SORT_KEY)
            layers.append(
                {
                    # route-rich interchanges reveal a zoom EARLIER —
                    # the importance proxy is full-only (``length`` op)
                    "//#id": "Route-rich interchanges reveal a zoom EARLY (z12) - importance proxy via route count (full-only: the length op is not subset-whitelisted)",
                    "id": "transport-stops-icons-major",
                    "type": "symbol",
                    "source": TRANSPORT_SOURCE_ID,
                    "source-layer": "stops",
                    "minzoom": 12,
                    "maxzoom": 14,
                    "filter": [
                        "all",
                        ["==", ["get", "location_type"], 1],
                        deepcopy(_TRANSPORT_IMPORTANT),
                    ],
                    "layout": {
                        "icon-image": deepcopy(layer["layout"]["icon-image"]),
                        "icon-size": [
                            "interpolate",
                            ["linear"],
                            ["zoom"],
                            12,
                            0.33,
                            14,
                            0.435,
                        ],
                        "symbol-sort-key": deepcopy(_TRANSPORT_SORT_KEY),
                    },
                    "paint": deepcopy(icon_paint),
                }
            )
        elif layer["id"] == "transport-stops-icons":
            layer["paint"] = {
                **deepcopy(layer.get("paint", {})),
                **deepcopy(icon_paint),
            }
            layer["layout"]["symbol-sort-key"] = deepcopy(_TRANSPORT_SORT_KEY)
            layers.extend(
                _plate_and_twin(
                    "transport-stops-selected",
                    minzoom=14,
                    maxzoom=17,
                    filt=_TRANSPORT_CIRCLE_FILTER,
                    icon_layer=layer,
                )
            )
        elif layer["id"] == "transport-stops-icons-detail":
            layer["paint"] = {
                **deepcopy(layer.get("paint", {})),
                **deepcopy(icon_paint),
            }
            layers.extend(
                _plate_and_twin(
                    "transport-stops-selected-detail",
                    minzoom=17,
                    maxzoom=None,
                    filt=_TRANSPORT_ICON_FILTER,
                    icon_layer=layer,
                )
            )
        layers.append(layer)
    # FULL only: icon + name in ONE symbol (the subset twin keeps its
    # separate, subset-clean label layers — text-optional and
    # text-variable-anchor are outside its whitelist). A name that would
    # collide is dropped (text-optional), never the icon, and no name
    # ever appears where the icon was culled — the orphan labels a
    # separate label layer places (advisor 2026-12-24). The subset's
    # label layers are dropped here; their floors and sizes carry over
    # (names z15, platform names z17).
    text_paint: dict[str, Any] = {
        "text-color": "#22303c",
        "text-halo-color": "#ffffff",
        "text-halo-width": 1.4,
    }
    merged: list[dict[str, Any]] = []
    for layer in layers:
        if layer["id"] in ("transport-stops-labels", "transport-stops-labels-detail"):
            continue
        if layer["id"] in ("transport-stops-icons", "transport-stops-icons-detail"):
            detail = layer["id"].endswith("-detail")
            text_size = (
                _size_ladder([(17, 12.0), (19, 14.0)])
                if detail
                else ["step", ["zoom"], 0, 15, 11, 16, 12]
            )
            layer["layout"].update(
                _poi_text_layout(
                    text_size,
                    ["Barlow Semi Condensed SemiBold", "Noto Sans Bold"],
                )
            )
            layer["layout"]["text-field"] = ["coalesce", ["get", "stop_name"], ""]
            layer["paint"] = {**layer.get("paint", {}), **text_paint}
        merged.append(layer)
    doc["layers"] = merged
    # the twins' manifest — what the frontend reads instead of guessing
    doc["metadata"] = _selected_twins_metadata(merged)
    return doc


def transport_style_subset(colors: dict[str, str] | None = None) -> dict[str, Any]:
    """The subset twin rebuilt with live category colors (map_seed
    passes them; the fallback palette covers fresh installs). Without
    this the Leaflet fallback drifts from the legend on the first
    admin color change."""
    return _transport_style_base({**TRANSPORT_FALLBACK_COLORS, **(colors or {})})


#: Module-level default (fallback palette) — tests import this; the
#: seed re-builds the document from the live category colors.
TRANSPORT_STYLE: dict[str, Any] = transport_style()


#: Sprite id for the transport overlay's BASEMAP presence. Unique vs
#: the overlay's own ``wd-transport`` (frontend sprite ids are
#: add-once — a shared id would let whichever pack loads first shadow
#: the other) and vs any basemap's native sprite ids.
TRANSPORT_BASEMAP_SPRITE_ID = "wd-basemap-transport"

#: Layer-id namespace for the basemap presence — the always-replace
#: contract (owner 2026-11-17): no ``replaces`` list to maintain. The
#: frontend hides every layer matching ``wd-basemap-<slug>-*`` when
#: the overlay is active; the ids alone carry the mapping.
#: Legacy id namespace of a presence family that differs from its slug —
#: the transport presence predates the slug-named namespace. The frontend
#: carries the same alias (utils/basemap-presence.ts
#: ``PRESENCE_PREFIX_ALIASES``); the admin preview strips by it.
_PRESENCE_PREFIX_ALIASES: dict[str, str] = {"transport-stops": "wd-basemap-transit-"}


def presence_layer_prefix(slug: str) -> str:
    """The ``wd-basemap-<family>-`` prefix of a POI family's passive
    presence layers — the always-replace namespace (frontend twin:
    ``presenceLayerPrefix`` in utils/basemap-presence.ts). Takes the
    family's slug (``transport-stops``) or its presence row's
    (``transport-stops-presence``)."""
    family = slug.removesuffix("-presence")
    return _PRESENCE_PREFIX_ALIASES.get(family, f"wd-basemap-{family}-")


_TRANSPORT_BASEMAP_PREFIX = presence_layer_prefix("transport-stops")[:-1]


def _presence_plate(
    *,
    layer_id: str,
    source: str,
    source_layer: str,
    filt: Any,
    ring: Any,
    radius: tuple[Any, ...],
) -> dict[str, Any]:
    """Selection plate of a PASSIVE presence icon (owner 2026-11-27: a
    selected presence icon gets the same ring a selected overlay icon
    gets — the toggle itself stays off). NO zoom floor (owner 2026-12-24:
    "right-click → chooser → pick a place: the popup opens but its icon is
    not drawn"): a place picked below its band's floor or importance gate
    still shows its ring and — through the twin, which takes the plate's
    zoom range — its icon; both are opacity-gated on feature-state
    ``selected``, so nothing draws for any other feature. The HOVER
    plate built from it is the exception — a tap target, it takes its
    icon layer's floor and gate (:func:`_hover_plate`).

    ``filt`` is the plate's OWN band without the zoom gate —
    :func:`ungated_filter` of its icon layer's filter (in a template the
    binding token that carries it): the band's kinds stay, because the
    plate is an opaque disc the frontend raises ABOVE the icons — one
    that also matched the other band's places covered a selected icon
    there (advisor 2026-12-25; the minor plate filtered on the count
    alone). A family without a minor band binds its minor plate a filter
    that matches nothing. Never a zoom clause: the place rings at any
    zoom.

    The overlay plate's own contract (see the transport overlay's
    ``_selected_plate`` and the accommodations overlay twin): white
    circle + ring, BOTH opacities gated on ``feature-state``
    ``selected``. The frontend's click pipeline (WdMapView
    ``setSelectedPoi``) writes that state to whatever feature was
    clicked — presence icons included — so the ring needs no frontend
    change. The stroke opacity is gated separately: it defaults to 1
    and would render for EVERY feature (the 2026-11-07 ring storm).
    Placed directly below its icon layer's TWIN — plate, twin, icon in
    document order: the icon always draws (allow-overlap) and paints
    over the plate, the twin (:func:`_selected_icon_twin`, right above
    the plate) is what the frontend raises with it for a selected place.
    """
    return {
        "//#id": "Selection plate: white circle + ring, opacity-gated on "
        "feature-state selected — the same ring a selected overlay icon gets",
        "id": layer_id,
        "type": "circle",
        "source": source,
        "source-layer": source_layer,
        "filter": filt,
        "paint": {
            "circle-blur": 0,
            "circle-color": "#ffffff",
            "circle-opacity": _selected_opacity(),
            # stroke opacity MUST be gated separately — it defaults to 1
            # and renders for EVERY feature regardless of circle-opacity
            "circle-stroke-opacity": _selected_opacity(),
            "circle-stroke-color": ring,
            "circle-stroke-width": _ring_width_ladder((14, 1.5, 19, 2.5)),
            "circle-radius": [
                "interpolate",
                ["linear"],
                ["zoom"],
                *radius,
            ],
        },
    }


#: Transit presence floors by mode (advisor 2026-12-24 — "main transport
#: a bit earlier"): a STATION shows from the lowest floor of the basic
#: GTFS route types it carries. Rail/metro and the lifts from z12,
#: ferry docks z13; tram, trolleybus and bus stations share the catch-all
#: band at z15 (:data:`TRANSPORT_PRESENCE_BUS_FLOOR` — owner 2026-12-25:
#: Zürich z14 drew ~30 tram stops per screen; z14 only with the transport
#: overlay on). Bern, phone viewport: 36 rail stations at z12, 5 at z14;
#: 21 tram+bus and 75 bus-only "stations" at z14.
TRANSPORT_PRESENCE_MODE_FLOORS: tuple[tuple[int, int], ...] = (
    (12, 2),  # rail
    (12, 1),  # metro
    (12, 12),  # monorail
    (12, 7),  # funicular
    (12, 6),  # gondola
    (12, 5),  # cable tram (aerial lift)
    (13, 4),  # ferry
)
#: The stations layer's floor (its lowest band).
TRANSPORT_PRESENCE_STATION_FLOOR: int = 12
#: The MAIN stations ride the ``top`` tier from here (advisor 2026-12-27:
#: "stations must not cull main labels" — the Visp station removed the
#: "Visp" town label at z12, Bern's removed "Spiegel" and "Wabern"): at
#: z12 a main station draws in the halts band instead, under the keepers,
#: yielding to the labels like every other presence icon.
TRANSPORT_PRESENCE_MAIN_FLOOR: int = 13
#: Bus-only stations (and stations of unnamed modes): the catch-all band.
TRANSPORT_PRESENCE_BUS_FLOOR: int = 15
#: Standalone stops (bus stops): owner 2026-12-24 — "only show early when
#: active": z16 as presence (names z17); the interactive transport
#: overlay keeps them from z14. Single-route bus/tram "stations"
#: (Transitland stop areas typed ``location_type`` 1) join them at z16
#: (advisor 2026-12-27): z15 means REAL, multi-route stations only.
TRANSPORT_PRESENCE_STOP_FLOOR: int = 16

#: Two routes or more: the station's serialized ``route_onestop_ids`` is
#: longer than this (~13–14 chars per route: one route 13–17 chars, two
#: 27+, measured on the Bern z12 tile — single-route bus "stations" 14–17,
#: Bärenplatz 258, Bahnhof 908).
TRANSPORT_PRESENCE_MULTI_ROUTE_IDS_LENGTH: int = 20


def _transport_presence_multi_route() -> list[Any]:
    """A REAL station: served by two routes or more (the route-count proxy
    of :func:`_transport_presence_route_rich`, at its lowest bar)."""
    return [
        ">",
        ["length", ["coalesce", ["get", "route_onestop_ids"], ""]],
        TRANSPORT_PRESENCE_MULTI_ROUTE_IDS_LENGTH,
    ]


#: The feed that owns the Swiss stations in Transitland's tiles.
TRANSPORT_PRESENCE_HOME_COUNTRY = "CH"
TRANSPORT_PRESENCE_HOME_FEED = "f-u0-switzerland"


def _transport_presence_not_a_foreign_twin() -> list[Any]:
    """Not a foreign feed's copy of a Swiss station. Transitland tiles
    carry a second record for stations that foreign operators serve
    (NS International and SNCF list Zürich HB, Basel SBB, Genève
    Cornavin … as their own stop areas, 40–60 m from the Swiss record):
    inside Switzerland only the Swiss feed's records draw, so one
    station is one icon and one name. Measured on the tiles around
    Zürich, Bern, Basel, Genève, Lugano, Chur and St. Gallen: 1183
    Swiss-feed stations against 22 foreign-feed copies. (A match
    expression: styl rejects literal arrays in filters.)"""
    return [
        "!",
        [
            "all",
            ["==", ["get", "adm0_iso"], TRANSPORT_PRESENCE_HOME_COUNTRY],
            ["!=", ["get", "feed_onestop_id"], TRANSPORT_PRESENCE_HOME_FEED],
        ],
    ]


def _transport_presence_station_filter(*, main: bool | None = None) -> list[Any]:
    """Stations (``location_type`` 1) banded by their most defining mode:
    a station shows from the LOWEST floor of the basic route types it
    carries (:data:`TRANSPORT_PRESENCE_MODE_FLOORS`); a station of a mode
    the table does not name (or without route types) takes the last
    band's floor + 1. Several ``["zoom"]`` comparisons and no zoom-based
    ``step``/``interpolate`` — the style spec admits any number of the
    former in a filter. The band's selection plate takes the same filter
    through :func:`ungated_filter`: the mode set stays, the floors go."""
    bands: dict[int, list[Any]] = {}
    for zoom, basic_type in TRANSPORT_PRESENCE_MODE_FLOORS:
        bands.setdefault(zoom, []).extend(
            _route_type_conditions(basic_type, subset=True)
        )
    zooms = sorted(bands)
    choices: list[Any] = [
        ["all", ["any", *bands[zoom]], [">=", ["zoom"], zoom]] for zoom in zooms
    ]
    # the catch-all band — every station of a mode the table does not
    # name (tram, trolleybus, bus): REAL stations, served by two routes or
    # more, from z15; Transitland types plain bus stop areas as
    # ``location_type`` 1 too, and those single-route "stations" wait for
    # the stops' floor (advisor 2026-12-27: ~6 of them drew at z15 in the
    # Bern phone viewport beside the bus stops that only start at z16)
    choices.append(
        [
            "all",
            _transport_presence_multi_route(),
            [">=", ["zoom"], TRANSPORT_PRESENCE_BUS_FLOOR],
        ]
    )
    choices.append([">=", ["zoom"], TRANSPORT_PRESENCE_STOP_FLOOR])
    conditions: list[Any] = [
        ["==", ["get", "location_type"], 1],
        _transport_presence_not_a_foreign_twin(),
        ["any", *choices],
    ]
    if main is not None:
        rail_or_metro: list[Any] = [
            "any",
            *_route_type_conditions(2, subset=True),
            *_route_type_conditions(1, subset=True),
        ]
        conditions.append(rail_or_metro if main else ["!", rail_or_metro])
    return ["all", *conditions]


#: MAIN stations — the only presence NAMES (owner 2026-12-27, binding:
#: "don't show labels for presence … except very important transport
#: (e.g. main stations)"): the route-rich proxy of round 3 at its highest
#: bar — the station's serialized ``route_onestop_ids`` is longer than
#: this (~13–14 chars per route, so ≥ 11 routes; MapLibre cannot parse
#: the JSON string, its length is the route-count proxy): Zürich HB 1249,
#: Basel SBB 754, Bern 643, Luzern, Genève, Interlaken Ost … The > 45
#: trailhead rule (Kandersteg 50, Zürich Wipkingen 37 …) is gone — those
#: are plain halts now, unnamed like every other presence band. Named
#: from z13 (12 px → 13 px from z16).
TRANSPORT_PRESENCE_MAIN_NAME_ZOOM: int = 13
TRANSPORT_PRESENCE_MAIN_NAME_LATER_ZOOM: int = 16
TRANSPORT_PRESENCE_MAIN_IDS_LENGTH: int = 150


def _transport_presence_main_station() -> list[Any]:
    """A MAIN station: served by eleven routes or more (the round-3
    route-rich proxy at its highest bar) — the top tier AND the only
    presence band with names."""
    return [
        ">",
        ["length", ["coalesce", ["get", "route_onestop_ids"], ""]],
        TRANSPORT_PRESENCE_MAIN_IDS_LENGTH,
    ]


#: Half a rank over the longest route list the key looks at (1500 chars).
TRANSPORT_PRESENCE_RICHNESS_WEIGHT = 0.5 / 1500


def _transport_presence_rail_filter(*, main: bool) -> list[Any]:
    """The rail/metro stations — the main filter — split by route
    richness (advisor 2026-12-27): ``main`` keeps the MAIN stations
    (:func:`_transport_presence_main_station`) from
    :data:`TRANSPORT_PRESENCE_MAIN_FLOOR`, which ride the ``top`` tier
    and carry the only presence names; otherwise the plain halts (every
    other rail/metro station, trailheads like Kandersteg included, plus
    the main stations below z13), which compose just below the overlays'
    slot (an Eyholz-type halt culled a groceries cluster from 8 px away)
    and are unnamed."""
    filt = _transport_presence_station_filter(main=True)
    clause = _transport_presence_main_station()
    if main:
        return [*filt, clause, [">=", ["zoom"], TRANSPORT_PRESENCE_MAIN_FLOOR]]
    return [
        *filt,
        [
            "any",
            ["!", clause],
            ["<", ["zoom"], TRANSPORT_PRESENCE_MAIN_FLOOR],
        ],
    ]


def _transport_presence_halt_plate_filter() -> list[Any]:
    """The selection plate of the plain-halts band: the band's filter
    ungated (:func:`ungated_filter` — its zoom split "not main, or below
    z13" ungates to TRUE) PLUS "not a main station": the ungated form
    alone would admit the main stations too. Their ring is the main
    band's plate (:func:`ungated_filter` of its icons' filter = the main
    stations, at ANY zoom — at z12 they draw in the halts band)."""
    ungated = ungated_filter(_transport_presence_rail_filter(main=False))
    return [*ungated, ["!", _transport_presence_main_station()]]


def _transport_presence_sort_key() -> list[Any]:
    """Collision priority of a station (ascending — the lowest key is
    placed first and wins): rail, metro, tram, trolleybus, ferry, the
    lifts, everything else (bus)."""

    def present(*basic_types: int) -> list[Any]:
        return [
            "any",
            *[
                condition
                for basic_type in basic_types
                for condition in _route_type_conditions(basic_type, subset=True)
            ],
        ]

    key: list[Any] = ["case"]
    for rank, modes in enumerate(((2,), (1,), (0, 11), (4,), (7, 6, 5, 12))):
        key.extend((present(*modes), rank))
    key.append(len(TRANSPORT_MODES))
    # within a mode the route-richest record wins (up to half a rank):
    # of two touching records of one station the interchange keeps its
    # icon and name
    # (a product, not a quotient: a bare "/" string is the serve-time
    # URL-resolution marker and would be rewritten)
    richness: list[Any] = [
        "*",
        ["min", ["length", ["coalesce", ["get", "route_onestop_ids"], ""]], 1500],
        TRANSPORT_PRESENCE_RICHNESS_WEIGHT,
    ]
    return ["-", key, richness]


def _transport_presence_stops_filter() -> list[Any]:
    """Standalone stops — a platform/stop (``location_type`` ≠ 1) without
    a parent station; parented platforms are represented by their station
    at these zooms (the overlay's neighborhood-band rule)."""
    return [
        "case",
        ["==", ["get", "location_type"], 1],
        False,
        ["has", "parent_station"],
        False,
        True,
    ]


def transport_presence_style(colors: dict[str, str] | None = None) -> dict[str, Any]:
    """The transport family's PASSIVE basemap presence (``role=presence``).

    "My POIs, not the basemap's" (owner 2026-11-17): stations show in
    the Wodore vector basemaps when the interactive overlay is OFF —
    "main transport a bit earlier" than the other POIs (owner 2026-12-24),
    banded by mode (:data:`TRANSPORT_PRESENCE_MODE_FLOORS`): rail/metro
    stations and the lifts from z12, ferry docks z13, tram, trolleybus
    and bus stations z15; rail/metro names from z14 (route-rich stations:
    interchanges and trailheads) / z16, tram/bus stations z17 —
    replacing the basemaps' native transit POIs (OFM ``poi_transit``,
    MTK ``wd-station*``: both removed). The style endpoint composes the
    row's document into basemap documents at SERVE time
    (api.basemap_composition; admin edits survive) and the CI dump
    composes the same way, so the validated document is the served
    document.

    Two bands, both collision-aware since 2026-12-24 (owner: "it should
    not collide — hide by importance"; supersedes "icons always draw" of
    2026-11-27) with the mode as the priority (``symbol-sort-key``):

    * ``wd-basemap-transit-stations`` (+ plate ``-stations-selected``,
      twin ``-stations-selected-icon``): the RAIL and METRO stations —
      collision-aware (two records of one station never draw twice) but
      the FIRST-placed symbol layer of the style (``top`` placement, the
      end of the layer list: they win against every basemap label and
      draw above the overlays) — and ``wd-basemap-transit-stations-other``
      (+ plate/twin): every other mode, collision-aware, ABOVE the street
      labels
      (directly below the keeper-label band — major city/peak labels stay
      on top, the labels below yield to a station). Icon and name in one
      symbol: a colliding name drops, never the station. Transitland
      types bus stop areas as ``location_type`` 1 too (75 bus-only
      "stations" in one Bern z14 phone viewport), hence their later
      floor;
    * ``wd-basemap-transit-stops`` (+ ``-stops-selected``,
      ``-stops-selected-icon``): standalone stops from z16, BELOW the
      basemap's road labels — street names win, the stops fill the gaps.

    While the overlay is on it replaces the presence (the frontend hides
    the family's ``wd-basemap-transit-*`` namespace — the legacy alias of
    this family's prefix).
    """
    palette = {**TRANSPORT_FALLBACK_COLORS, **(colors or {})}
    prefix = TRANSPORT_BASEMAP_SPRITE_ID + ":"

    icon_image: list[Any] = ["case"]
    for slug, basic_type in TRANSPORT_MODES:
        for cond in _route_type_conditions(basic_type, subset=True):
            icon_image += [
                cond,
                prefix + f"mono/transport.transport.{slug}",
            ]
    icon_image.append(prefix + "mono/transport.transport")

    icon_paint: dict[str, Any] = {
        "icon-color": _transport_color_expr(palette, subset=True),
        "icon-halo-color": "#ffffff",
        "icon-halo-width": _size_ladder(_PRESENCE_HALO_STOPS),
        "icon-halo-blur": 0,
    }
    text_paint = _poi_text_paint(deepcopy(icon_paint["icon-color"]))

    def band(
        suffix: str,
        minzoom: int,
        filt: list[Any],
        placement: str | None,
        icon_size: list[Any],
        radius: tuple[Any, ...],
        extra_layout: dict[str, Any] | None = None,
        text_layout: dict[str, Any] | None = None,
        plate_filt: list[Any] | None = None,
    ) -> list[dict[str, Any]]:
        """plate, twin, icons — the twin is DERIVED from the icon layer
        (:func:`_selected_icon_twin`: the same ladder, no text) and sits
        right after its plate. The plate takes the band's filter without
        its zoom floors (:func:`ungated_filter`) — or ``plate_filt`` where
        the ungated form would overshoot: the mode set stays, a plate of
        one band never matches a station of the other — a selected
        station rings at any zoom. ``text_layout`` names the band (the
        MAIN stations only, owner 2026-12-27); without it the icons carry
        no text at all."""
        plate: dict[str, Any] = _presence_plate(
            layer_id=f"{_TRANSPORT_BASEMAP_PREFIX}-{suffix}-selected",
            source="wd-basemap-transitland-stops",
            source_layer="stops",
            filt=ungated_filter(filt) if plate_filt is None else plate_filt,
            ring=_TRANSPORT_SELECTED_RING,
            radius=radius,
        )
        icons: dict[str, Any] = {
            "id": f"{_TRANSPORT_BASEMAP_PREFIX}-{suffix}",
            "type": "symbol",
            "source": "wd-basemap-transitland-stops",
            "source-layer": "stops",
            "minzoom": minzoom,
            "filter": filt,
            "layout": {
                "icon-image": icon_image,
                "icon-size": icon_size,
                "icon-padding": _PRESENCE_ICON_PADDING,
                "symbol-sort-key": _transport_presence_sort_key(),
                **(text_layout or {}),
                **(extra_layout or {}),
            },
            "paint": {**icon_paint, **(text_paint if text_layout else {})},
        }
        twin = _selected_icon_twin(
            plate=plate, icon_layer=icons, id_property=ONESTOP_ID_PROPERTY
        )
        # a tap target like the icons: the band's floor and its banded,
        # floored filter (NOT the plate's ungated one)
        hover = _hover_plate(plate, icons)
        layers = [hover, plate, twin, icons]
        if placement is not None:
            icons["metadata"] = {PRESENCE_PLACEMENT_KEY: placement}
            # the hover plate rides its icons' tier (see the template band)
            hover["metadata"] = deepcopy(icons["metadata"])
            if placement in (PLACEMENT_TOP, PLACEMENT_BELOW_OVERLAYS):
                # the whole band rides the tier: plate and twin stay
                # right under / over their icons
                plate["metadata"] = deepcopy(icons["metadata"])
                twin["metadata"] = deepcopy(icons["metadata"])
        return layers

    # the MAIN rail/metro stations are the FIRST-placed symbol layer of
    # the whole style (``top`` placement: the end of the layer list —
    # advisor 2026-12-24: Bern HB lost its box to the "Bern" city label
    # at z13) but collision-aware like every other band:
    # ``icon-allow-overlap`` drew duplicate station records twice (Zürich
    # HB) and let overlay icons sit on stations. The other modes yield to
    # them. The only presence NAMES (owner 2026-12-27): from z13, one
    # weight heavier from z16 (12 → 13 px).
    stations = band(
        "stations",
        minzoom=TRANSPORT_PRESENCE_MAIN_FLOOR,
        filt=_transport_presence_rail_filter(main=True),
        placement=PLACEMENT_TOP,  # placed before every other symbol layer
        icon_size=_size_ladder(_TRANSIT_MAIN_ICON_SIZE_STOPS),
        radius=_glyph_plate_radius(_TRANSIT_MAIN_ICON_SIZE_STOPS),
        extra_layout={"icon-padding": 3},
        text_layout={
            **_poi_text_layout(
                [
                    "step",
                    ["zoom"],
                    0,
                    TRANSPORT_PRESENCE_MAIN_NAME_ZOOM,
                    12,
                    TRANSPORT_PRESENCE_MAIN_NAME_LATER_ZOOM,
                    13,
                ],
                ["literal", ["Barlow Semi Condensed SemiBold", "Noto Sans Bold"]],
                offset=1.0,
            ),
            "text-field": ["coalesce", ["get", "stop_name"], ""],
        },
    )
    # the PLAIN rail/metro halts (every station that is not a main one,
    # trailheads like Kandersteg included — and the MAIN stations below
    # z13) compose just below the overlays' slot (advisor 2026-12-27: an
    # active overlay icon may displace a halt — the Eyholz halt culled the
    # Coop+Landi cluster from 8 px away — and so may every keeper);
    # unnamed. Reversible: move them back to ``top`` (the owner's call is
    # pending).
    halts = band(
        "stations-halts",
        minzoom=TRANSPORT_PRESENCE_STATION_FLOOR,
        filt=_transport_presence_rail_filter(main=False),
        placement=PLACEMENT_BELOW_OVERLAYS,
        icon_size=_size_ladder(_TRANSIT_MAIN_ICON_SIZE_STOPS),
        radius=_glyph_plate_radius(_TRANSIT_MAIN_ICON_SIZE_STOPS),
        extra_layout={"icon-padding": 3},
        plate_filt=_transport_presence_halt_plate_filter(),
    )
    other_stations = band(
        "stations-other",
        minzoom=TRANSPORT_PRESENCE_STATION_FLOOR,
        filt=_transport_presence_station_filter(main=False),
        placement=None,
        icon_size=_size_ladder(_TRANSIT_OTHER_ICON_SIZE_STOPS),
        radius=_glyph_plate_radius(_TRANSIT_OTHER_ICON_SIZE_STOPS),
    )
    stops = band(
        "stops",
        minzoom=TRANSPORT_PRESENCE_STOP_FLOOR,
        filt=_transport_presence_stops_filter(),
        placement=PLACEMENT_STREET_LABELS,
        icon_size=_size_ladder(_TRANSIT_STOPS_ICON_SIZE_STOPS),
        radius=_glyph_plate_radius(_TRANSIT_STOPS_ICON_SIZE_STOPS),
    )
    # later layer = placed first = wins a collision: the rail/metro layers
    # last of the block (their tiers are the composer's business)
    layers: list[dict[str, Any]] = [*other_stations, *stations, *halts, *stops]
    return {
        # A PRESENCE-layer style document (role=presence row, one per
        # family, composed into the basemaps linked to it): spec-legal
        # root keys only — the layer IDS carry the always-replace
        # namespace (wd-basemap-transit-*), and compose_basemap_style
        # places the stations directly below the keeper-label band and
        # the stops below the street labels (a presence block never
        # carries a slot).
        "version": 8,
        "name": "transport-stops-presence",
        "glyphs": GLYPHS,
        "sprite": [
            {
                "id": TRANSPORT_BASEMAP_SPRITE_ID,
                "url": "{{env:MARTIN_TILE_URL}}/sdf_sprite/transport",
            }
        ],
        "sources": {
            "wd-basemap-transitland-stops": {
                "type": "vector",
                "tiles": ["{{env:MARTIN_TILE_URL}}/transitland_stops/{z}/{x}/{y}.mlt"],
                "encoding": "mlt",
                # the stations' floor — nothing is requested below it
                "minzoom": TRANSPORT_PRESENCE_STATION_FLOOR,
                "maxzoom": 14,
                # The SAME stable identity the interactive overlay
                # promotes: a click on a passive station icon must
                # resolve to the same place the overlay's popup opens
                # (feature.id = onestop_id, not the geometry index).
                "promoteId": "onestop_id",
            }
        },
        "layers": layers,
        # the twins' manifest — what the frontend reads instead of
        # guessing twins by suffix (merged into the basemaps this
        # block composes into by compose_basemap_style)
        "metadata": _selected_twins_metadata(layers),
    }


#: The accommodations presence's floor (advisor 2026-12-24): icons z14
#: (every accommodation carries importance 80 — density is collision's
#: job). Never named (owner 2026-12-27: no presence labels but the main
#: stations).
ACCOMMODATIONS_PRESENCE_FLOOR: int = 14


def accommodations_presence_style() -> dict[str, Any]:
    """The accommodations family's PASSIVE basemap presence.

    Zoomed-in only — icons z14 (:data:`ACCOMMODATIONS_PRESENCE_FLOOR`,
    later than the interactive overlay's z5 clusters; owner 2026-12-24:
    "presence POIs are too early … most at street level"), ALWAYS the
    mono icon in the category color (SDF tint, no per-kind icon art),
    never named (owner 2026-12-27) and collision-aware. The block is
    composed directly
    below the keeper-label band — labels from the first keeper layer up
    stay on top, the rest yield (see compose_basemap_style). Every icon
    is collision-aware since 2026-12-24 (owner: "it should not collide —
    hide by importance"; supersedes the 2026-11-23 "always draw and never
    claim space" exemption): a place yields to what was placed before it
    and claims its box for what comes after. The layer ids carry the
    always-replace namespace the frontend hides while the interactive
    overlay is toggled on. The selection plate has its icon twin
    (:func:`_selected_icon_twin`) and the document its
    ``wd:selected_twins`` manifest.
    """
    prefix = presence_layer_prefix("accommodations")
    # the one band's filter — raw places, no gate (every accommodation is
    # importance 80): the icons' and, as the plate's own (:func:`ungated_filter`,
    # nothing to drop here), the selection plate's
    band_filter: list[Any] = ["<=", ["get", "count"], 1]
    # plate, twin, icon: the twin is DERIVED from the icon layer
    # (:func:`_selected_icon_twin` — the same ladder, so the two cannot
    # drift apart) and sits right after its plate; the icon always
    # draws over the plate, the twin over both when raised.
    plate: dict[str, Any] = _presence_plate(
        layer_id=f"{prefix}selected",
        source="wd-basemap-accommodations",
        source_layer="geoplaces",
        filt=ungated_filter(band_filter),
        # the overlay plate's ring: the icon's category color
        # (feature-state color), the fixed fallback
        ring=[
            "case",
            ["to-boolean", ["feature-state", "color"]],
            ["feature-state", "color"],
            "#2673bf",
        ],
        radius=_presence_plate_radius(),
    )
    icons: dict[str, Any] = {
        "//#id": "z14+ mono icons in the category color, never named — "
        "collision-aware (every place is importance 80, so collision "
        "alone paces a village of huts), importance-sorted",
        "id": f"{prefix}icons",
        "type": "symbol",
        "source": "wd-basemap-accommodations",
        "source-layer": "geoplaces",
        "minzoom": ACCOMMODATIONS_PRESENCE_FLOOR,
        "filter": band_filter,
        "layout": {
            # mono only at every zoom (owner: "always with mono
            # icon") — the SDF sheet tints with icon-color
            "icon-image": [
                "coalesce",
                [
                    "image",
                    [
                        "concat",
                        ACCOMMODATIONS_SPRITE_ID + ":mono/amenity.",
                        ["get", "category_identifier"],
                    ],
                ],
                [
                    "image",
                    ACCOMMODATIONS_SPRITE_ID + ":mono/amenity.accommodation.unknown",
                ],
            ],
            "icon-size": _size_ladder(_PRESENCE_ICON_SIZE_STOPS),
            "icon-padding": _PRESENCE_ICON_PADDING,
            "symbol-sort-key": _poi_sort_key(),
        },
        "paint": {
            "icon-color": [
                "coalesce",
                ["get", "color"],
                "#718096",
            ],
            "icon-halo-color": "#ffffff",
            "icon-halo-width": _size_ladder(_PRESENCE_HALO_STOPS),
            "icon-halo-blur": 0,
        },
    }
    layers: list[dict[str, Any]] = [
        _hover_plate(plate, icons),
        plate,
        _selected_icon_twin(
            plate=plate, icon_layer=icons, id_property=SLUG_ID_PROPERTY
        ),
        icons,
    ]
    return {
        "version": 8,
        "name": "accommodations-presence",
        "glyphs": GLYPHS,
        "sprite": [
            {
                "id": ACCOMMODATIONS_SPRITE_ID,
                "url": "{{env:MARTIN_TILE_URL}}/sdf_sprite/accommodation",
            }
        ],
        "sources": {
            "wd-basemap-accommodations": {
                "type": "vector",
                "tiles": [
                    (
                        "{{env:MARTIN_TILE_URL}}/geoplaces/{z}/{x}/{y}.mlt"
                        + ACCOMMODATIONS_TILE_QUERY
                    )
                ],
                "encoding": "mlt",
                # the floor of the only layer reading it (icons z14)
                "minzoom": ACCOMMODATIONS_PRESENCE_FLOOR,
                "maxzoom": 14,
                # same stable identity as the interactive overlay
                "promoteId": "slug",
            }
        },
        "layers": layers,
        # the twins' manifest — what the frontend reads instead of
        # guessing twins by suffix (merged into the basemaps this
        # block composes into by compose_basemap_style)
        "metadata": _selected_twins_metadata(layers),
    }


# Basemap label layers that render OVER composed POI blocks — major
# cities (place ranks 1–2) and ALL peak labels: the band the frontend
# keeps interactive overlays below (its KEEPER_LABEL_PREFIXES) and the
# admin preview inserts overlays below (owner 2026-11-23: icons render
# BEHIND the main labels). ONE definition for every backend insertion.
#
# The Liberty-derived fallback basemap names its peaks differently —
# peak-rank* — and Liberty lists its layers the other way round, the
# peak labels FIRST (under everything). Its fixture lists the four peak
# layers directly after label_village, so they draw OVER the village
# labels and under the town and city labels (owner 2026-12-27, see the
# village band below; until then they sat under the village labels and
# the presence drew under every label — owner 2026-11-28). The band
# knows the Liberty peak ids, and "before the first keeper layer" means
# the same thing there as in the MTK basemaps.
#
# Only the peaks. ``label_city`` is NOT added: it would also match the
# VISIBLE world-satellite-hybrid basemap (label_city at index 33) —
# rotating its token and moving overlays in the admin preview — for no
# gain, since the fallback's band starts at its peaks. The frontend's
# KEEPER_LABEL_PREFIXES carries no Liberty id either, deliberately: it
# would move interactive overlays on the fallback basemaps, and on the
# fixture-based one only correctly AFTER this fixture is reseeded.
KEEPER_LABEL_PREFIXES: tuple[str, ...] = (
    "place_point_label_rank_1",
    "place_point_label_rank_2",
    "place_peak_label_",
    "peak-rank",
)

#: The labels an ACTIVE overlay may displace and the PASSIVE presence
#: yields to — the basemap's village and hamlet names of Maptoolkit DATA
#: rank ≥ 15 (Brigerbad, Glis, Unterseen, hamlets; advisor 2026-12-27,
#: on the groceries "empty band" at Eyholz z12: an overlay the user
#: turned on must not be culled by them). The wodore MTK basemaps split
#: ``place_point_label_rank_3`` (data ranks 14–17) at 14/15 into
#: ``…_ge15`` (this band) and ``…_le14`` (Kandersteg, Naters, Frutigen,
#: Adelboden, Wilderswil, Lauterbrunnen, Wengen, Eyholz — a keeper that
#: keeps the ``place_point_label_rank_3`` prefix); ``place_line_label_rank_3``
#: belongs to the ≥ 15 group. Ranks 14 and under, every peak and the
#: route-rich rail/metro stations win against an overlay icon (the
#: 2026-11-23 rule); the passive presence yields exactly as before,
#: being basemap content. The authored documents list every keeper above
#: this group, so the overlay anchor (the FIRST keeper in style order,
#: the frontend's ``resolveOverlayAnchor`` cap — ``place_peak_label_rank_3``
#: in MTK) sits above the villages and the presence cap
# (:func:`presence_cap_index`) below them. The OpenFreeMap fallback is
#: not split (its ``village`` class has no rank cut): there overlays
# stay below every village label, as before.
VILLAGE_LABEL_PREFIXES: tuple[str, ...] = (
    "place_point_label_rank_3_ge15",
    "place_line_label_rank_3",
)


#: Bump on EVERY change to how a basemap is composed from its rows —
#: compose_basemap_style, the keeper band above, a presence style's
#: layer structure. api.basemap_composition folds it into the style
#: version token and the body-cache digest, so a composition change
#: rotates ``?v=`` even when no row's data changed (otherwise an
#: immutable URL could serve the previous stacking for up to a year).
#: Same pattern as the tile sources' ``revision`` (tile_assets.py).
STYLE_COMPOSITION_REVISION = 8  # 8: overlays above the village labels, the presence below them (the village band); 7: every POI family has a presence (seven low-tier blocks composed); 6: top tier (rail/metro stations placed first); 5: two-tier presence (keeper band / below the street labels), merged icon+name layers

#: Serve order of the presence blocks — the cross-family collision
#: priority (advisor 2026-12-24: MapLibre places the LAST layer of a
#: style first within a tile zoom, and the first-placed symbol wins a
#: collision, so the block composed highest — first in this tuple — wins
#: against the ones below it): transit stations before hospitals before
#: accommodations before the outdoor shops; the low-tier bands (below
#: the street labels) keep the same relative order. A presence slug the
#: tuple does not name sorts after the named ones, alphabetically.
PRESENCE_SERVE_ORDER: tuple[str, ...] = (
    "transport-stops-presence",
    "health_and_emergency-presence",
    "accommodations-presence",
    "outdoor_services-presence",
    "restaurant-presence",
    # the low-tier families, all below the street labels: tourism first
    # (advisor 2026-12-27 — major sights beat shops), then the overlays'
    # catalog order decides who yields to whom when two of them touch
    "tourism-presence",
    *(f"{family}-presence" for family in POI_LOW_TIER_FAMILIES if family != "tourism"),
)


def presence_serve_key(slug: str) -> tuple[int, str]:
    """Sort key of a presence row's slug in :data:`PRESENCE_SERVE_ORDER`."""
    try:
        return (PRESENCE_SERVE_ORDER.index(slug), slug)
    except ValueError:
        return (len(PRESENCE_SERVE_ORDER), slug)


def keeper_label_index(layers: list[dict[str, Any]]) -> int | None:
    """Index of the FIRST keeper-label layer in a style's layer list —
    the bottom of the band interactive overlays stay below (the
    ``places`` anchor, the frontend's cap) — ``None`` when the style has
    no keeper labels (raster/external basemaps)."""
    return next(
        (
            index
            for index, layer in enumerate(layers)
            if str(layer.get("id", "")).startswith(KEEPER_LABEL_PREFIXES)
        ),
        None,
    )


def presence_cap_index(layers: list[dict[str, Any]]) -> int | None:
    """Index of the first KEEPER **or village** label layer in a style's
    layer list — the bottom of the label stack the PASSIVE presence's
    high tier stays below (one group lower than the interactive
    overlays: a village or hamlet name wins against a presence icon and
    loses against an overlay icon, owner 2026-12-27). ``None`` when the
    style has neither (raster/external basemaps)."""
    prefixes = (*KEEPER_LABEL_PREFIXES, *VILLAGE_LABEL_PREFIXES)
    return next(
        (
            index
            for index, layer in enumerate(layers)
            if str(layer.get("id", "")).startswith(prefixes)
        ),
        None,
    )


#: The basemap's own street/road name layers, by layer-id prefix (MTK
#: ``road_*_label``, OpenFreeMap ``highway-name-*``, Liberty
#: ``road_label``/``housenum_label``). A LOW-tier presence band composes
#: below the first of them in style order — placed after every street
#: name, so the names win and the band fills the gaps between them.
STREET_LABEL_PREFIXES: tuple[str, ...] = (
    "road_",
    "road-",
    "highway-name",
    "highway_name",
    "street_",
    "street-",
    "housenum_label",
)


def _has_text_field(layer: Mapping[str, Any]) -> bool:
    return layer.get("type") == "symbol" and "text-field" in (layer.get("layout") or {})


def _is_basemap_label(layer: Mapping[str, Any]) -> bool:
    """A label layer of the BASEMAP itself — a presence band carries its
    names on its own icon layers (``wd-basemap-<family>-*``), which are
    never an anchor for another band."""
    return _has_text_field(layer) and not str(layer.get("id", "")).startswith(
        "wd-basemap-"
    )


def street_label_index(layers: list[dict[str, Any]]) -> int | None:
    """Where a LOW-tier presence band goes: the index of the FIRST street
    label layer below the presence cap — the band lands right above it in
    the list, i.e. below every street name. No street labels: before the
    first text-bearing symbol layer below the presence cap (every label
    wins); no such layer either: ``None`` (:func:`compose_basemap_style`
    then takes the cap, or appends)."""
    limit = presence_cap_index(layers)
    if limit is None:
        limit = len(layers)
    for index, layer in enumerate(layers[:limit]):
        layer_id = str(layer.get("id", ""))
        if layer_id.startswith(STREET_LABEL_PREFIXES) and _is_basemap_label(layer):
            return index
    for index, layer in enumerate(layers[:limit]):
        if _is_basemap_label(layer):
            return index
    return None


def layer_placement(layer: Mapping[str, Any]) -> str:
    """The presence band a layer belongs to: ``PLACEMENT_KEEPER_BAND``
    unless the layer's ``metadata`` names ``PLACEMENT_STREET_LABELS``,
    ``PLACEMENT_BELOW_OVERLAYS`` or ``PLACEMENT_TOP``."""
    metadata = layer.get("metadata")
    if isinstance(metadata, dict):
        placement = metadata.get(PRESENCE_PLACEMENT_KEY)
        if placement in _COMPOSED_PLACEMENTS:
            return placement
    return PLACEMENT_KEEPER_BAND


def compose_basemap_style(
    doc: dict[str, Any],
    blocks: list[dict[str, Any]],
    anchors: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Merge overlay basemap blocks into a basemap style document.

    Generic serve/dump-time composition (owner 2026-11-17, slot
    anchors 2026-11-18, two-tier presence 2026-12-24):

    * sprite entries append (deduped by id — a basemap's own ids win);
    * sources merge (existing ids win);
    * each block inserts before its SLOT's anchor —
      ``anchors[block["slot"]]["before"]``, the SAME insertion-point
      system the frontend uses for overlays (one mechanism, no
      per-basemap name lists in the block). No anchor for the slot (the
      presence rows carry none): directly BELOW the label stack from the
      village labels up (:func:`presence_cap_index` — keepers and
      ``VILLAGE_LABEL_PREFIXES``): a village or hamlet name wins against
      a passive icon, and so does every city and peak — while the
      INTERACTIVE overlays sit one group higher, before the first keeper
      (the ``places`` anchor), above the village labels (owner
      2026-12-27). In the MTK basemaps the cap is
      ``place_line_label_rank_3``: everything above it — the rank-3
      place labels, all peak labels from rank 3 up, place and water
      labels of ranks 1–2 — is placed before the icons and stays on top;
      everything in between moves below them — roads, paths, parks,
      contour labels, place and water ranks 3–5. No keeper or village
      labels (external basemap): before the first symbol layer carrying
      a ``text-field`` (the label band — POIs belong there); no symbols
      at all: append.
    * a presence block's layers whose ``metadata`` names the
      ``street-labels`` placement (:data:`PRESENCE_PLACEMENT_KEY` — the
      LOW tier: restaurants, practices, bus stops) insert below the
      street labels instead (:func:`street_label_index`): placed after
      every street name, they yield to them and fill the gaps. The high
      tier keeps its block order;
    * a layer whose ``metadata`` names the ``below-overlays`` placement
      (:data:`PLACEMENT_BELOW_OVERLAYS`: the plain rail/metro halts) goes
      just below the overlays' slot — before the FIRST keeper layer in
      style order, i.e. above the labels an active overlay may displace
      (place ranks ≥ 15) and under every keeper; without keepers, right
      above the high tiers just placed;
    * a layer whose ``metadata`` names the ``top`` placement
      (:data:`PLACEMENT_TOP`: the route-rich rail/metro stations) goes to
      the very END of the layer list — placed before every other symbol
      layer (the basemap's place labels too) and drawn above the overlays;
    * the blocks' ``wd:selected_twins`` manifests
      (:data:`SELECTED_TWINS_METADATA_KEY`) append to the basemap's own,
      in block order — the composed document lists every selection twin
      it carries (the frontend raises a selected presence icon like an
      overlay's). A block without the key contributes nothing; a
      basemap without twins of its own gains the key only when a block
      brings one.

    Blocks arrive highest priority first — the cross-family collision
    order, :data:`PRESENCE_SERVE_ORDER`, which every caller (serve, dump,
    admin preview through the serve path) applies with
    :func:`presence_serve_key` — and the first one wins a collision: it is
    composed LAST in the layer list, as MapLibre places later layers
    first.

    The caller passes a copy; this mutates and returns ``doc``.
    """
    low_tier: list[dict[str, Any]] = []
    high_tier: list[dict[str, Any]] = []
    top_tier: list[dict[str, Any]] = []
    # ``blocks`` arrive HIGHEST priority first (:data:`PRESENCE_SERVE_ORDER`
    # — the serve path and the dump sort them by :func:`presence_serve_key`).
    # Compose the LOWEST priority first: every insertion lands after the
    # previous ones (the keeper band's index moves with them), and MapLibre
    # places the layer LATER in the list first — so the first block ends up
    # last, directly under the keeper band, and wins every collision
    # (verified in MapLibre GL JS: of two overlapping symbols the later
    # layer is the one drawn).
    for block in reversed(blocks):
        doc.setdefault("sprite", [])
        known = {s.get("id") for s in doc["sprite"] if isinstance(s, dict)}
        known_urls = {s.get("url") for s in doc["sprite"] if isinstance(s, dict)}
        for entry in block.get("sprite", []):
            # Dedup by id AND url — MapLibre rejects duplicate sprite
            # URLs in one style; a repeated URL must reuse the surviving
            # entry's id in icon references.
            if entry.get("id") not in known and entry.get("url") not in known_urls:
                doc["sprite"].append(deepcopy(entry))
        for sid, source in block.get("sources", {}).items():
            doc.setdefault("sources", {}).setdefault(sid, deepcopy(source))
        layers = block.get("layers", [])
        if not layers:
            continue
        low_tier.extend(
            layer
            for layer in layers
            if layer_placement(layer) == PLACEMENT_STREET_LABELS
        )
        top_tier.extend(
            layer for layer in layers if layer_placement(layer) == PLACEMENT_TOP
        )
        high = [
            layer for layer in layers if layer_placement(layer) == PLACEMENT_KEEPER_BAND
        ]
        below_overlays = [
            layer
            for layer in layers
            if layer_placement(layer) == PLACEMENT_BELOW_OVERLAYS
        ]
        index: int | None = None
        slot = block.get("slot")
        if slot and isinstance(anchors, dict):
            slot_anchor = anchors.get(slot)
            if isinstance(slot_anchor, dict) and slot_anchor.get("before"):
                ids = [layer.get("id") for layer in doc["layers"]]
                if slot_anchor["before"] in ids:
                    index = ids.index(slot_anchor["before"])
        if index is None:
            # below the village labels first, then the label band (see docstring)
            cap = presence_cap_index(doc["layers"])
            if cap is not None:
                index = cap
        if index is None:
            # label-band fallback: first symbol layer with a text field
            for i, layer in enumerate(doc["layers"]):
                if _is_basemap_label(layer):
                    index = i
                    break
        high_tier.extend(high)
        if index is None:
            doc["layers"].extend(deepcopy(high))
        else:
            doc["layers"][index:index] = deepcopy(high)
        if below_overlays:
            # just below the overlays' slot: before the first keeper in
            # style order (the slot's bottom — the village labels an
            # overlay may displace lie under it); later blocks land above
            # earlier ones, as everywhere in the composer
            slot = keeper_label_index(doc["layers"])
            if slot is None:
                slot = len(doc["layers"]) if index is None else index + len(high)
            doc["layers"][slot:slot] = deepcopy(below_overlays)
        twins = document_twins(block)
        if twins:
            _append_selected_twins(doc, twins)
    if low_tier:
        # every block's HIGH tier placed, the LOW tiers follow in serve
        # order: below the street labels — their index is below the
        # keeper band, the insertions above did not move it — so every
        # street name is placed first and wins. A basemap without any
        # label below the keeper band takes the low tier right under the
        # high tiers just placed (the list's later layers win, so it must
        # never land after them).
        street = street_label_index(doc["layers"])
        if street is None:
            high_ids = {str(layer.get("id")) for layer in high_tier}
            street = next(
                (
                    index
                    for index, layer in enumerate(doc["layers"])
                    if str(layer.get("id")) in high_ids
                ),
                len(doc["layers"]),
            )
        doc["layers"][street:street] = deepcopy(low_tier)
    if top_tier:
        # LAST in the list = placed first: the top tier wins every
        # collision against every other symbol layer (a block composed
        # earlier in ``top_tier`` order is a LOWER priority — blocks
        # iterate lowest first) and draws above everything below it
        doc["layers"].extend(deepcopy(top_tier))
        # the twins manifest lists the twins in DOCUMENT order (the
        # contract the frontend's raise step and the tests rely on): the
        # top tier's twins moved to the end of the list
        manifest = (doc.get("metadata") or {}).get(SELECTED_TWINS_METADATA_KEY)
        if isinstance(manifest, list):
            position = {
                str(layer.get("id")): index for index, layer in enumerate(doc["layers"])
            }
            manifest.sort(
                key=lambda entry: position.get(str(entry.get("twin")), len(position))
            )
    return doc


def document_twins(document: Mapping[str, Any]) -> list[dict[str, Any]]:
    """The ``wd:selected_twins`` entries a document's ``metadata``
    declares — :func:`selected_twins_manifest` read back from a finished
    document (the manifest a presence block carries into
    :func:`compose_basemap_style`). Anything that is not a list of
    objects reads as none."""
    metadata = document.get("metadata")
    twins = (
        metadata.get(SELECTED_TWINS_METADATA_KEY)
        if isinstance(metadata, dict)
        else None
    )
    if not isinstance(twins, list):
        return []
    return [entry for entry in twins if isinstance(entry, dict)]


def _append_selected_twins(doc: dict[str, Any], entries: list[dict[str, Any]]) -> None:
    """Append manifest ``entries`` to ``doc``'s ``wd:selected_twins``
    list (created on demand — a document without the key stays without
    it when nothing is appended)."""
    metadata = doc.setdefault("metadata", {})
    if not isinstance(metadata, dict):
        return
    existing = metadata.setdefault(SELECTED_TWINS_METADATA_KEY, [])
    if isinstance(existing, list):
        existing.extend(deepcopy(entries))


def osm_raster_style() -> dict[str, Any]:
    """Keyless OSM raster (weak-GPU variant, frontend parity)."""
    return raster_style(
        "osm-raster",
        [
            f"https://{host}.tile.openstreetmap.org/{{z}}/{{x}}/{{y}}.png"
            for host in ("a", "b", "c")
        ],
        attribution="© OpenStreetMap contributors",
    )


def swisstopo_pixelkarte_style() -> dict[str, Any]:
    """CH pixelkarte raster (country-only basemap, frontend parity).

    The pixelkarte WMTS serves JPEG — the default PNG template 400s and
    the basemap shows nothing (verified against wmts.geo.admin.ch).
    """
    return raster_style(
        "ch-swisstopo-raster",
        swisstopo_wmts_urls("ch.swisstopo.pixelkarte-farbe", fmt="jpeg"),
        attribution="swisstopo",
    )


def tile_server_url() -> str:
    """The Martin origin used for placeholder resolution at serve time."""
    return resolve_setting("MARTIN_TILE_URL")


# ── The code-side template documents ─────────────────────────────────
#
# Assembled LAST in the module: the builders above share helpers with the
# inline styles (``_presence_plate``, the ladders) that are defined
# further down. Keyed ``(slug, profile)`` like the ``MapStyleTemplate``
# rows. Pure (no database): the seed upserts them, the CI dump binds them
# with the seed's bindings, the parity test binds them against the
# committed fixtures (``fixtures/style_parity/``).
STYLE_TEMPLATES: dict[tuple[str, str], dict[str, Any]] = {
    (POI_OVERLAY_TEMPLATE, "full"): poi_overlay_template(),
    (POI_OVERLAY_TEMPLATE, "subset"): poi_overlay_template_subset(),
    (POI_PRESENCE_TEMPLATE, "full"): poi_presence_template(),
}
