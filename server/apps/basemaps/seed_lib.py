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
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qsl

from server.apps.envvars.registry import resolve_setting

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
#: a SELECTED feature keeps while it is hovered (:data:`_SELECTED_STATE`
#: is the first branch of both hover-halo expressions, hover the second).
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
#: mirrors and the id property it filters on — ``//``-prefixed, so it is
#: copied, never scanned, and stripped on every serve/dump/validate path
#: (like ``//#id``); :func:`selected_twins_manifest` derives the manifest
#: from it, so the manifest can never drift from the layers.
TWIN_ANNOTATION_KEY = "//wd:selected-twin"


def matches_nothing(id_property: str) -> list[Any]:
    """The filter of an icon twin at rest: no RAW feature carries an
    empty id (a hut's slug and a Transitland ``onestop_id`` never are),
    so the twin lays out nothing until the frontend replaces the filter
    with the selected place's id on click (and restores this one on
    deselect — the frontend's ``twinHiddenFilter``). Known gap, kept for
    parity with the existing twins: the geoplaces tiles' anonymous
    server-side CLUSTER features carry ``slug: ''`` below a family's raw
    floor, so an OVERLAY twin redraws clusters there too; the presence
    twins sit above the raw floor."""
    return ["==", ["get", id_property], ""]


def _selected_icon_twin(
    *,
    plate: Mapping[str, Any],
    icon_layer: Mapping[str, Any],
    id_property: str = SLUG_ID_PROPERTY,
    icon_size: list[Any] | None = None,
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
    halo itself fixed white with no blur and NEVER recolored on hover —
    the twin is the selected state, hover lives in the icon layer. The
    plate's zoom range: a plate is cut for exactly its icon band, and the
    twin draws where its plate draws (no key where that is the source's
    own floor — the plate carries none there either). The filter matches
    nothing on ``id_property`` (:func:`matches_nothing`).

    The layer documents itself in a ``//`` comment (:data:`TWIN_ANNOTATION_KEY`):
    the manifest is derived from the finished layer list
    (:func:`selected_twins_manifest`).
    """
    layout = icon_layer["layout"]
    paint = icon_layer["paint"]
    twin: dict[str, Any] = {
        "//#id": (
            "Selection-plate twin: the icon redrawn ON TOP of its plate, "
            "declutter-proof — matches nothing until the frontend sets the "
            f"filter to the selected place's {id_property} on click"
        ),
        TWIN_ANNOTATION_KEY: {"icons": icon_layer["id"], "id": id_property},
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
    }
    return twin


def selected_twins_manifest(
    layers: Iterable[Mapping[str, Any]],
) -> list[dict[str, str]]:
    """The ``wd:selected_twins`` entries of a layer list, in document
    order — one per twin layer, read off the twin's own annotation
    (:data:`TWIN_ANNOTATION_KEY`), never a hand-kept table:

    * ``plate`` — the selection plate the twin is raised with (the
      twin's id without its suffix),
    * ``twin`` — the twin layer's id,
    * ``icons`` — the icon layer it redraws,
    * ``id`` — the feature property the frontend sets the twin's filter
      to (``slug`` / ``onestop_id``).

    A document without twins yields ``[]``.
    """
    entries: list[dict[str, str]] = []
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


#: Absolute zoom ladders shared with the accommodations overlay — a
#: marker is the same size at the same zoom whatever the overlay's
#: floor (MapLibre clamps below the first stop). Scaled down 2026-12-07
#: (owner): the 48px art at ~0.3-0.5 — ~15px at z11, ~19px at z13, ~23px
#: at z16 — instead of 26-48px, with the halo ladder below tracking it.
_AMENITY_ICON_SIZE_STOPS: list[tuple[int, float]] = [
    (7, 0.12),
    (9, 0.22),
    (11, 0.32),
    (13, 0.4),
    (16, 0.48),
    (20, 0.56),
]

#: The accommodations overlay's INDIVIDUAL icons (``wd-accommodations``)
#: ride their own, larger ladder — owner-tuned, unchanged since the
#: overlay's first release (#479) — and so does their selected-icon
#: twin: it is a redraw of that very icon on its selection plate, and
#: the plate's ``circle-radius`` (5.4 / 10 / 16 / 21 / 27 / 33) is cut as
#: 24 × these stops + 3 px. Sized with the cluster ladder above instead
#: (as the twin was from #492 to 2026-12-18), it drew a SMALLER copy of
#: the icon nested inside the selected one (z13: 0.4 against 0.75).
#: Clusters keep the cluster ladder; these sizes are the owner's —
#: never change the twin on its own.
_ACCOMMODATIONS_ICON_SIZE_STOPS: list[tuple[int, float]] = [
    (7, 0.1),
    (9, 0.3),
    (11, 0.55),
    (13, 0.75),
    (16, 1.0),
    (20, 1.25),
]

#: Cluster nodes render the SAME per-kind icon as individuals, NO
#: count labels — slightly bigger, scaled by member count: 1.1× at
#: count 2 → 1.8× at count ≥ 12 (MapLibre ``interpolate`` clamps
#: beyond the outer stops; membership itself comes from
#: ``GET /v1/geoplaces/near`` on click, never from the tile).
_CLUSTER_COUNT_SCALE: list[Any] = [
    "interpolate",
    ["linear"],
    ["get", "count"],
    1,
    1.0,
    2,
    1.1,
    12,
    1.8,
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
#: HOVERED in the hover-halo expressions: a selected icon never
#: changes its halo color while it is hovered (owner 2026-12-18:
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

# The halo color at rest (:data:`_HALO_DEFAULT_COLOR`, defined with the
# selection twins it is the fixed halo of) is also what a SELECTED
# feature keeps while it is hovered (:data:`_SELECTED_STATE` is the
# first branch of both hover-halo expressions, hover the second).


def _hover_halo_color() -> list[Any]:
    """Halo color on hover: the marker's own category color instead of
    white (owner 2026-11-08: hover must be clearly distinct from the
    selected state — selected shows the white plate + ring; hover ONLY
    recolors the halo: no plate, no size change, no opacity change).
    A selected feature keeps the white halo even while hovered
    (owner 2026-12-18: selected beats hovered)."""
    return [
        "case",
        _SELECTED_STATE,
        _HALO_DEFAULT_COLOR,
        _HOVER_STATE,
        ["coalesce", ["get", "color"], "#718096"],
        _HALO_DEFAULT_COLOR,
    ]


#: Selection ring color (transport): a FIXED accent — deliberately NOT
#: the mode color, so the active state never reads as a bigger hover
#: (owner 2026-11-16: hover recolors the halo in the mode color; the
#: selected plate + this ring is the only active signal). Same accent
#: the accommodation overlays use as their ring fallback.
_TRANSPORT_SELECTED_RING = "#2673bf"


def _transport_hover_halo_color(palette: dict[str, str]) -> list[Any]:
    """Halo color on hover for transport stops: the stop's dominant
    MODE color instead of white — the transport twin of
    :func:`_hover_halo_color` (transitland stops carry no ``color``
    property; the mode case chain is the color source). Same owner
    rule: hover ONLY recolors the halo — and a selected stop keeps its
    white halo while hovered (:data:`_SELECTED_STATE` first)."""
    return [
        "case",
        _SELECTED_STATE,
        _HALO_DEFAULT_COLOR,
        _HOVER_STATE,
        _transport_color_expr(palette),
        _HALO_DEFAULT_COLOR,
    ]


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


_AMENITY_HALO_STOPS: list[tuple[int, float]] = [
    (7, 0.35),
    (9, 0.5),
    (11, 0.7),
    (13, 0.9),
    (16, 1.2),
    (20, 1.5),
]
_AMENITY_TEXT_SIZE_STOPS: list[tuple[int, float]] = [
    (11, 10),
    (14, 12.5),
    (17, 14),
]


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
    * z10+: raw icons + labels for every place (names from z11 via
      ``max_label_zoom``), icon ladder primitive → mono like the huts.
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
        # category ring, hover-faint/selected-solid.
        "//#id": "Selection plate: white circle + category ring, hover-faint / selected-solid (opacity-gated on feature-state)",
        "id": "wd-accommodations-selected",
        "type": "circle",
        "source": ACCOMMODATIONS_SOURCE_ID,
        "source-layer": GEOPLACES_SOURCE,
        "layout": {"visibility": "visible"},
        "paint": {
            "circle-blur": 0,
            "circle-color": "#ffffff",
            # selected-ONLY (owner: hover must not look like
            # active — hover lives in the icon halo alone)
            "circle-opacity": [
                "case",
                ["boolean", ["feature-state", "selected"], False],
                1,
                0,
            ],
            # stroke opacity MUST be gated separately — it
            # defaults to 1 and renders for EVERY feature
            # regardless of circle-opacity (the 2026-11-07
            # blue-ring storm: hundreds of thin rings covered
            # the map at city zooms).
            "circle-stroke-opacity": [
                "case",
                ["boolean", ["feature-state", "selected"], False],
                1,
                0,
            ],
            "circle-stroke-color": [
                "case",
                ["to-boolean", ["feature-state", "color"]],
                ["feature-state", "color"],
                "#2673bf",
            ],
            "circle-stroke-width": [
                "interpolate",
                ["linear"],
                ["zoom"],
                7,
                1.5,
                16,
                2.5,
            ],
            "circle-radius": [
                "interpolate",
                ["linear"],
                ["zoom"],
                7,
                ["*", 5.4, _CLUSTER_COUNT_SCALE],
                9,
                ["*", 10, _CLUSTER_COUNT_SCALE],
                11,
                ["*", 16, _CLUSTER_COUNT_SCALE],
                13,
                ["*", 21, _CLUSTER_COUNT_SCALE],
                16,
                ["*", 27, _CLUSTER_COUNT_SCALE],
                20,
                ["*", 33, _CLUSTER_COUNT_SCALE],
            ],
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
            # Raw places only (count==1); names are '' server-side
            # below z11 (max_label_zoom) so the text simply never
            # renders there.
            "text-field": ["get", "name"],
            "text-size": [
                "interpolate",
                ["linear"],
                ["zoom"],
                11,
                10,
                14,
                12.5,
                17,
                14,
            ],
            "text-font": ["Barlow Semi Condensed SemiBold", "Noto Sans Bold"],
            "text-anchor": "bottom",
            # Collision-aware declutter EXCEPT from z11
            # (accommodations always visible — owner exemption).
            # sort-key ASCENDING → importance negated.
            "text-allow-overlap": False,
            "symbol-sort-key": ["-", 0, ["get", "importance"]],
            "text-overlap": "never",
            "text-optional": True,
            "text-variable-anchor": ["bottom", "top", "right", "left"],
            "text-radial-offset": 0.6,
            "icon-overlap": "always",  # icons never yield NOR claim — labels survive
            "icon-ignore-placement": True,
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
            "icon-halo-color": _hover_halo_color(),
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
        {
            # Server-side clusters (count>1): the SAME per-kind icon
            # as individuals — no count labels, slightly bigger with
            # member count (1.1× at 2 → 1.8× at ≥ 12; membership
            # comes from GET /v1/geoplaces/near on click). The
            # decluttered country view until the raw icons graduate.
            "//#id": "Server-side clusters (count>1): same per-kind icon as individuals, slightly bigger with member count - the decluttered country view until raw icons graduate",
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
                # Collision-aware declutter EXCEPT from z11: the
                # accommodations overlay is the owner-exempted
                # category (fully visible around z11/12 — always
                # wins against other POIs). sort-key ASCENDING →
                # importance negated.
                "icon-overlap": "always",  # icons never yield NOR claim — labels survive
                "icon-ignore-placement": True,
                "symbol-sort-key": ["-", 0, ["get", "importance"]],
            },
            "paint": {
                "icon-color": ["coalesce", ["get", "color"], "#718096"],
                # Halo LADDER (absolute px, #478); hover recolors
                # ONLY the halo (category color) — no plate
                "icon-halo-color": _hover_halo_color(),
                "icon-halo-width": _size_ladder(_AMENITY_HALO_STOPS),
                "icon-halo-blur": 0,
                "icon-opacity": 0.85,
            },
        },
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
                "//#id": "Server-side clusters (count>1): same per-kind icon as individuals, slightly bigger with member count - the decluttered country view until raw icons graduate",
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


#: Everything the generic builder needs per subtree. The bands are
#: IMPORTANCE-scaled (live staging counts/averages, verified 2026-11-03):
#:
#:   tier A (avg importance >= 50) — restaurant (51.2, 23k),
#:       health_and_emergency (54.7, 7k), outdoor_services (63.9, 4k):
#:       min_zoom 5, cluster_max_zoom 7 — accommodation parity (clusters
#:       z5–7, transition z8–9, individual z10+).
#:   tier B (~30–50) — groceries (45.1), shopping (38.3), services (35.0),
#:       finance (33.5), tourism (29.5, 45k places but low importance):
#:       min_zoom 9, cluster_max_zoom 9 — bubbles at first appearance,
#:       individual z12+.
#:   tier C (< 30) — utilities (26.0: toilets, drinking water —
#:       "only visible when zoomed in close"), automotive (14.2, 44k):
#:       min_zoom 13, cluster_max_zoom 11 — hybrid at the floor (dense
#:       pockets clustered, isolated points raw), individual z14+.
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
    cluster_max_zoom: int
    max_label_zoom: int
    order: int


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
        cluster_max_zoom=7,
        max_label_zoom=11,
        order=12,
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
        cluster_max_zoom=7,
        max_label_zoom=11,
        order=13,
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
        cluster_max_zoom=7,
        max_label_zoom=11,
        order=14,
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
        cluster_max_zoom=9,
        max_label_zoom=11,
        order=15,
    ),
    "shopping": AmenityOverlaySpec(
        subtree="shopping",
        name="Shopping",
        description=(
            "Shops and retail from the POI database (geoplaces vector "
            "tiles, server-clustered, MLT via Martin)."
        ),
        min_zoom=9,
        cluster_max_zoom=9,
        max_label_zoom=11,
        order=16,
    ),
    "tourism": AmenityOverlaySpec(
        subtree="tourism",
        name="Tourism",
        description=(
            "Attractions, museums and viewpoints from the POI database "
            "(geoplaces vector tiles, server-clustered, MLT via Martin)."
        ),
        min_zoom=9,
        cluster_max_zoom=9,
        max_label_zoom=11,
        order=17,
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
        cluster_max_zoom=9,
        max_label_zoom=11,
        order=18,
    ),
    "finance": AmenityOverlaySpec(
        subtree="finance",
        name="Finance",
        description=(
            "Banks and ATMs from the POI database (geoplaces vector "
            "tiles, server-clustered, MLT via Martin)."
        ),
        min_zoom=9,
        cluster_max_zoom=9,
        max_label_zoom=11,
        order=19,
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
    ),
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
#: importance gate's tile-parameter hook (design D6 A′).
POI_TILE_URL_TEMPLATE: str = (
    "{{env:MARTIN_TILE_URL}}/geoplaces/{z}/{x}/{y}.mlt"
    "?category_tree={{layer.category_tree}}"
    "&fields=color,parent_color,parent_slug,"
    "category_identifier,importance,count,name,slug,"
    "elevation"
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
      (:data:`FORWARDABLE_CLUSTER_PARAMS`),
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
      :data:`ZOOM_CLUSTER_PARAMS`).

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
        if name not in FORWARDABLE_CLUSTER_PARAMS:
            return (
                f"{name!r} is not a cluster parameter the frontend forwards "
                "on cluster clicks (allowed: "
                f"{', '.join(sorted(FORWARDABLE_CLUSTER_PARAMS))})"
            )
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
        problem = _cluster_param_value_problem(name, raw)
        if problem is not None:
            return problem
    return None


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
    exemption ``icon-overlap`` / ``icon-ignore-placement`` on the clusters
    and raw layers are optional structure — a ``null`` binding removes the
    property (today's documents carry none). The icon-size ladders carry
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
        # equivalent. Doubles as the hover affordance (faint plate;
        # the frontend drives hover/selected feature states).
        # Circles never collide, so the plate can sit above the
        # symbol layers and lift the marker visually.
        "id": f"{source_id}-selected",
        "type": "circle",
        "source": source_id,
        "source-layer": GEOPLACES_SOURCE,
        "layout": {"visibility": "visible"},
        "paint": {
            "circle-blur": 0,
            "circle-color": "#ffffff",
            # selected-ONLY (owner: hover must not look like
            # active — hover lives in the icon halo alone)
            "circle-opacity": [
                "case",
                ["boolean", ["feature-state", "selected"], False],
                1,
                0,
            ],
            # stroke opacity MUST be gated separately — it defaults
            # to 1 and renders for EVERY feature regardless of
            # circle-opacity (the 2026-11-07 blue-ring storm).
            "circle-stroke-opacity": [
                "case",
                ["boolean", ["feature-state", "selected"], False],
                1,
                0,
            ],
            "circle-stroke-color": [
                "case",
                ["to-boolean", ["feature-state", "color"]],
                ["feature-state", "color"],
                "#2673bf",
            ],
            "circle-stroke-width": [
                "interpolate",
                ["linear"],
                ["zoom"],
                7,
                1.5,
                16,
                2.5,
            ],
            # radius ≈ rendered glyph half + 3px (24 × the icon size
            # ladder + 3); × count scale so selected clusters
            # plate correctly (count=1 → 1.0)
            "circle-radius": [
                "interpolate",
                ["linear"],
                ["zoom"],
                7,
                ["*", 5.4, _CLUSTER_COUNT_SCALE],
                9,
                ["*", 10, _CLUSTER_COUNT_SCALE],
                11,
                ["*", 16, _CLUSTER_COUNT_SCALE],
                13,
                ["*", 21, _CLUSTER_COUNT_SCALE],
                16,
                ["*", 27, _CLUSTER_COUNT_SCALE],
                20,
                ["*", 33, _CLUSTER_COUNT_SCALE],
            ],
        },
    }
    raw: dict[str, Any] = {
        "id": source_id,
        "type": "symbol",
        "source": source_id,
        "source-layer": GEOPLACES_SOURCE,
        "minzoom": "{{layer.min_zoom}}",
        # The raw-icon layer's filter — the importance gate's
        # style-level hook binds here (default: today's count
        # filter, see POI_RAW_COUNT_FILTER).
        "filter": "{{layer.raw_filter}}",
        "layout": {
            # Raw places only (count==1); names are '' server-side
            # below max_label_zoom so the text simply never renders
            # there.
            "text-field": ["get", "name"],
            "text-size": _size_ladder(_AMENITY_TEXT_SIZE_STOPS),
            "text-font": ["Barlow Semi Condensed SemiBold", "Noto Sans Bold"],
            "text-anchor": "bottom",
            # NO allow-overlap: collision-aware decluttering; sort-key
            # ASCENDING → importance negated
            "text-allow-overlap": False,
            "symbol-sort-key": ["-", 0, ["get", "importance"]],
            "text-overlap": "never",
            "text-optional": True,
            # labels relocate instead of dropping when crowded
            "text-variable-anchor": ["bottom", "top", "right", "left"],
            "text-radial-offset": 0.6,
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
            "icon-halo-color": _hover_halo_color(),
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
        {
            # Server-side clusters (count>1): the SAME per-kind icon as
            # individuals — no count labels, slightly bigger with member
            # count (1.1× at 2 → 1.8× at ≥ 12; membership comes from
            # GET /v1/geoplaces/near on click) until the raw icons
            # graduate at cmz+2 (+1 for the z10+ style flip).
            "id": f"{source_id}-clusters",
            "type": "symbol",
            "source": source_id,
            "source-layer": GEOPLACES_SOURCE,
            "minzoom": "{{layer.min_zoom}}",
            "filter": cluster_filter,
            "layout": {
                "icon-image": _poi_icon_ladder(),
                "icon-size": scaled_clusters,
                # NO allow-overlap: MapLibre declutters; sort-key is
                # ASCENDING (lower wins) so importance is NEGATED — the
                # most-important cluster survives collisions.
                "symbol-sort-key": ["-", 0, ["get", "importance"]],
                # Optional collision exemption (null removes the
                # property) — the accommodations overlay's z11+
                # exemption, bindable per group.
                "icon-overlap": "{{layer.icon_overlap}}",
                "icon-ignore-placement": "{{layer.icon_ignore_placement}}",
            },
            "paint": {
                "icon-color": ["coalesce", ["get", "color"], "#718096"],
                # HALO LADDER, not a constant: halo width is ABSOLUTE
                # pixels and does NOT scale with icon-size (#478) — a
                # constant on the small low-zoom cluster icons rendered
                # as a solid white plate behind the glyph.
                "icon-halo-width": _size_ladder(_AMENITY_HALO_STOPS),
                "icon-halo-blur": 0,
                # hover: ONLY the halo recolors (category color)
                "icon-halo-color": _hover_halo_color(),
                "icon-opacity": 0.85,
            },
        },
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
    filter (no ``all`` / ``>=`` in the whitelist).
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
                "minzoom": "{{layer.min_zoom}}",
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


#: Per-group binding values of the ten POI overlays — the former
#: ``AmenityOverlaySpec`` band fields as DATA (design D10): the group is
#: the category tree and its sprite collection, the icon names start with
#: the group's sprite id, and the two band zooms ride the tile URL and
#: the label step. The floor stays the row's ``min_zoom`` column
#: (built-in ``{{layer.min_zoom}}``); name/description/order stay catalog
#: fields on the row.
POI_BINDINGS: dict[str, dict[str, Any]] = {
    spec.subtree: {
        "category_tree": spec.subtree,
        "sprite_collection": spec.subtree,
        "icon_root": f"wd-sdf-{spec.subtree}",
        "cluster_max_zoom": spec.cluster_max_zoom,
        "max_label_zoom": spec.max_label_zoom,
    }
    for spec in AMENITY_OVERLAYS.values()
}


def poi_bindings(group: str, profile: str = "full") -> dict[str, Any]:
    """The seed bindings of one POI group for a profile (a copy).

    Full and subset rows carry the same group facts; only ``icon_root``
    differs — the SDF pack id ``wd-sdf-<group>`` on the full profile, the
    regular pack id ``wd-<group>`` on the subset twin.
    """
    values = dict(POI_BINDINGS[group])
    if profile == "subset":
        values["icon_root"] = f"wd-{group}"
    return values


#: Families that get a passive basemap presence (owner decision
#: 2026-12-08: tier A — the groups with the early floors), with the icon
#: floor and the label floor to be judged visually on staging before they
#: are fixed (design D5, Open Questions 4). A coordinated release with the
#: frontend, which keeps two hard-coded lists per family
#: (``PRESENCE_FAMILIES``, the amenity selection entry's presence
#: layers): the family is added to both before or with the backend rows.
POI_PRESENCE_FAMILIES: tuple[str, ...] = (
    "restaurant",
    "health_and_emergency",
    "outdoor_services",
)
POI_PRESENCE_ICON_FLOOR: int = 12
POI_PRESENCE_LABEL_ZOOM: int = 15


def poi_presence_bindings(family: str) -> dict[str, Any]:
    """The seed bindings of one family's presence row (a copy).

    The family's own facts (``family``, ``sprite_collection``,
    ``label_min_zoom``) plus the group's band values from
    :data:`POI_BINDINGS` (``category_tree``, ``cluster_max_zoom``,
    ``max_label_zoom`` — minus ``icon_root``): the presence tile URL takes
    the same bindings as the overlay's, so both request identical tiles."""
    values = {
        key: value for key, value in POI_BINDINGS[family].items() if key != "icon_root"
    }
    values.update(
        family=family,
        sprite_collection=family,
        label_min_zoom=POI_PRESENCE_LABEL_ZOOM,
    )
    return values


def poi_presence_template() -> dict[str, Any]:
    """``poi-presence`` [full] — the POI families' passive basemap presence.

    The accommodations presence grammar (:func:`accommodations_presence_style`)
    with the family as an explicit binding (the row slug ends in
    ``-presence``, design D5): source ``wd-basemap-<family>``, layer ids
    ``wd-basemap-<family>-{selected,selected-icon,icons,labels}`` — the
    always-replace
    namespace the frontend derives from the overlay's slug and hides while
    the interactive overlay is on — and a sprite entry that REUSES the
    overlay's sprite id ``wd-sdf-<family>`` under the same URL (MapLibre
    admits one sprite id per URL; same id + same URL is left alone). The
    tile URL is the overlay template's (:data:`POI_TILE_URL_TEMPLATE` —
    same bindings incl. ``tile_extra_params``), so toggling the overlay
    reuses the tiles the presence already fetched and an importance-gated
    overlay agrees with its presence. Icons always draw and never claim
    space from the row's ``min_zoom``; names claim and declutter each
    other from ``label_min_zoom``. Full profile only (SDF halo paints,
    ``symbol-sort-key``); composition stays the explicit
    ``presence_layers`` opt-in per basemap and never applies to subset
    basemap rows. The selection plate has its icon twin
    (:func:`_selected_icon_twin`), listed in the ``wd:selected_twins``
    manifest the bound document carries.
    """
    # the always-replace namespace (frontend twin: presenceLayerPrefix
    # derives ``wd-basemap-<overlay slug>-`` from the overlay's slug)
    namespace = "wd-basemap-{{layer.family}}-"
    source = "wd-basemap-{{layer.family}}"
    sprite_id = "wd-sdf-{{layer.family}}"
    icons_floor: int | str = "{{layer.min_zoom}}"
    labels_floor: int | str = "{{layer.label_min_zoom}}"
    # plate, twin, icon, labels: the twin is DERIVED from the icon
    # layer (:func:`_selected_icon_twin` — the same ladder, so the two
    # cannot drift apart) and sits right after its plate; the icon
    # always draws over the plate, the twin over both when raised.
    plate: dict[str, Any] = _presence_plate(
        layer_id=f"{namespace}selected",
        source=source,
        source_layer=GEOPLACES_SOURCE,
        minzoom=icons_floor,
        # the icons layer's own unclustered filter
        filt=["<=", ["get", "count"], 1],
        # the overlay plate's ring: the icon's category color
        # (feature-state color), the fixed fallback
        ring=[
            "case",
            ["to-boolean", ["feature-state", "color"]],
            ["feature-state", "color"],
            "#2673bf",
        ],
        # the overlay plate's ladder is cut for its large icons;
        # these are 0.3 → 0.38, so ~28 px per unit of icon-size
        # (the transport plate's ratio) gives the ring
        radius=(POI_PRESENCE_ICON_FLOOR, 8.5, 16, 11, 20, 13),
    )
    icons: dict[str, Any] = {
        "//#id": "mono icons in the category color — ALWAYS drawn "
        "(allow-overlap + ignore-placement: never culled by its "
        "neighbours, never claiming space either — the "
        "accommodations presence's exemption, mirrored). Names live "
        "in the label layer",
        "id": f"{namespace}icons",
        "type": "symbol",
        "source": source,
        "source-layer": GEOPLACES_SOURCE,
        "minzoom": icons_floor,
        "filter": ["<=", ["get", "count"], 1],
        "layout": {
            # mono only at every zoom — the SDF sheet tints with
            # icon-color; a missing leaf icon coalesces to the
            # family ROOT icon (the overlay's fallback)
            "icon-image": [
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
            ],
            "icon-size": [
                "interpolate",
                ["linear"],
                ["zoom"],
                POI_PRESENCE_ICON_FLOOR,
                0.3,
                16,
                0.38,
            ],
            "icon-allow-overlap": True,
            "icon-ignore-placement": True,
        },
        "paint": {
            "icon-color": ["coalesce", ["get", "color"], "#718096"],
            "icon-halo-color": "#ffffff",
            "icon-halo-width": _size_ladder(_AMENITY_HALO_STOPS),
            "icon-halo-blur": 0,
        },
    }
    layers: list[dict[str, Any]] = [
        plate,
        _selected_icon_twin(plate=plate, icon_layer=icons),
        icons,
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
                # the presence's own floor: nothing is requested below it
                "minzoom": icons_floor,
                "maxzoom": 14,
                # same stable identity as the interactive overlay
                "promoteId": "slug",
            }
        },
        "layers": [
            *layers,
            {
                "//#id": "names — importance-sorted so the notable places "
                "win; they claim their space (minor labels yield) and "
                "declutter each other; no icon is ever evicted by a name "
                "(icons always draw)",
                "id": f"{namespace}labels",
                "type": "symbol",
                "source": source,
                "source-layer": GEOPLACES_SOURCE,
                "minzoom": labels_floor,
                "filter": ["<=", ["get", "count"], 1],
                "layout": {
                    "text-field": ["coalesce", ["get", "name"], ""],
                    "text-font": [
                        "Barlow Semi Condensed Regular",
                        "Noto Sans Regular",
                    ],
                    "text-size": [
                        "interpolate",
                        ["linear"],
                        ["zoom"],
                        15,
                        10,
                        17,
                        12,
                    ],
                    "text-anchor": "left",
                    "text-offset": [0.9, 0],
                    # ascending sort with negated importance → the MOST
                    # important places first → they win collision
                    "symbol-sort-key": ["-", 0, ["get", "importance"]],
                },
                "paint": {
                    "text-color": "hsla(220, 14%, 42%, 1)",
                    "text-halo-blur": 0.5,
                    "text-halo-color": "rgba(242, 247, 244, 0.9)",
                    "text-halo-width": 1,
                },
            },
        ],
        # the twins' manifest — what the frontend reads instead of
        # guessing twins by suffix; compose_basemap_style merges it into
        # every basemap this block composes into
        "metadata": _selected_twins_metadata(layers),
    }


# The importance-gate hooks' schema descriptions (spec "Optional importance
# gate" — the four facts the schemas must state).
_TILE_EXTRA_PARAMS_DESCRIPTION = (
    "Appended verbatim to the tile URL after cache_ttl_days=1 — the "
    "importance gate's tile-parameter hook (design D6 A′), e.g. "
    '"&importance_threshold=65" with cluster_max_zoom 9: everything stays '
    "clustered through z9, places of importance ≥ 65 are raw from z10 while "
    "the rest stay clustered (gated places stay CLUSTERED instead of "
    "vanishing). Needs NO frontend change — but may only set cluster "
    "parameters the frontend forwards on cluster clicks: "
    "importance_threshold, cluster_max_zoom, cluster_radius_m, "
    "cluster_ref_zoom (cluster_low_zoom_offset would desync a clicked "
    "cluster's members until the frontend forwards it); the seed rejects any "
    "other parameter, and any value the tile function cannot take (an "
    "importance_threshold outside PostgreSQL's integer range, a zoom "
    "outside 0–24, a radius beyond the planet). Choose thresholds per group "
    "against the real importance distribution. Empty = off."
)
_RAW_FILTER_DESCRIPTION = (
    "Filter of the raw-icon layer (today: raw places only, count == 1) — the "
    "importance gate's style-level hook (design D6 A). An admin may bind a "
    "zoom × importance gate such as "
    '["all", ["==", ["get", "count"], 1], [">=", ["get", "importance"], '
    '["step", ["zoom"], 65, 11, 50, 13, 30, 14, 0]]]: importance ≥ 65 until '
    "z11, ≥ 50 until z13, ≥ 30 until z14, nothing from z14 on. The example "
    "flattens at z14 BY CHOICE — a filter's zoom is the FLOORED VIEW zoom "
    "(MapLibre reparses overzoomed vector tiles), so stops above the "
    "source's maxzoom remain possible. Hides icons only; tiles are "
    "unchanged. REPLACED CLIENT-SIDE by the frontend's type filter on the "
    "layers listed in the filter config (map.setFilter) until a frontend "
    "change composes authored filters. Choose thresholds per group against "
    "the real importance distribution. The documented example is pinned by "
    "fixtures/styles/poi-overlay-gated-sample--medium--full.json."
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
                "Server-side clustering ceiling of the tile URL (the "
                "transition zone above it graduates high-importance places raw)"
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
        "raw_filter": {
            "type": "json",
            "default": deepcopy(POI_RAW_COUNT_FILTER),
            "description": _RAW_FILTER_DESCRIPTION,
        },
        "icon_overlap": {
            "type": "string",
            "default": None,
            "description": (
                "Optional ``icon-overlap`` of the cluster and raw layers (e.g. "
                '"always" — the accommodations overlay\'s exemption); null '
                "removes the property (MapLibre declutters)"
            ),
        },
        "icon_ignore_placement": {
            "type": "boolean",
            "default": None,
            "description": (
                "Optional ``icon-ignore-placement`` of the cluster and raw layers "
                "(true: icons never evict basemap labels); null removes the property"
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
        "label_min_zoom": {
            "type": "integer",
            "min": 0,
            "max": 24,
            "description": (
                "Zoom the family's names appear from (icons always draw from the "
                "row's min_zoom)"
            ),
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
    carries the given basic GTFS type.

    Transitland serializes the sorted distinct codes comma-space
    separated (``"[2, 3]"``, ``"[3]"``, ``"[0, 2, 11]"``) — MVT
    properties cannot carry arrays. MapLibre has no regex and no
    string replace, so membership is substring-position based:

    * SUBSET (whitelist: case/in/get only): the four EXACT
      delimiter-bounded positions ``"[<c>]"``, ``"[<c>, "``,
      ``", <c>, "``, ``", <c>]"``. Shorter prefixes would make metro
      (1) false-match trolleybus (11) and monorail (12) strings.
    * FULL: normalize once via ``let`` — ``", " + slice(s, 1, -1) + ","``
      turns ``"[0, 2, 11]"`` into ``", 0, 2, 11,"`` so the single
      needle ``", <c>,"`` is exact by construction (both sides always
      delimited). ``to-string`` of a missing property yields "null"/
      "" → the normalized string matches nothing.

    ``let``/``var``/``concat``/``slice``/``to-string`` are outside the
    subset whitelist — subset documents MUST pass ``subset=True``.
    Type note: a non-string ``route_types_basic`` (real array →
    ``"[0,2]"`` without spaces, number, boolean) matches nothing and
    quietly falls through to the neutral fallback — acceptable until
    Transitland ever changes the serialization.
    """
    haystack = ["get", "route_types_basic"]
    if subset:
        return [
            ["in", needle, haystack]
            for needle in (
                f"[{basic_type}]",
                f"[{basic_type}, ",
                f", {basic_type}, ",
                f", {basic_type}]",
            )
        ]
    return [["in", f", {basic_type},", ["var", "rt"]]]


#: FULL-profile normalization input: ``"[0, 2, 11]"`` → ``", 0, 2, 11,"``
_RT_NORMALIZED = [
    "concat",
    ", ",
    ["slice", ["to-string", ["get", "route_types_basic"]], 1, -1],
    ",",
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
    the same mode in the same priority order. FULL wraps the chain in
    a ``let`` binding the normalized haystack (see
    :func:`_route_type_conditions`).
    """
    expr: list[Any] = ["case"]
    for slug, basic_type in TRANSPORT_MODES:
        for cond in _route_type_conditions(basic_type, subset=subset):
            expr += [cond, outputs[slug]]
    expr.append(fallback)
    if subset:
        return expr
    return ["let", "rt", _RT_NORMALIZED, expr]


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
                        0.16,
                        13,
                        0.28,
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
                        0.3,
                        14,
                        0.35,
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
                    "icon-size": [
                        "interpolate",
                        ["linear"],
                        ["zoom"],
                        14,
                        0.35,
                        16,
                        0.5,
                    ],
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
                        0.5,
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
    * hover recolors ONLY the halo to the mode color
      (:func:`_transport_hover_halo_color` — same owner rule as the
      amenity overlays: no plate, no size change);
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
        "icon-halo-color": _transport_hover_halo_color(palette),
        "icon-halo-width": _size_ladder(_AMENITY_HALO_STOPS),
        "icon-halo-blur": 0,
    }

    def _selected_plate(
        layer_id: str, minzoom: int, maxzoom: int | None, filt: list[Any]
    ) -> dict[str, Any]:
        plate: dict[str, Any] = {
            # SELECTION PLATE — white plate, mode ring, selected-only
            # (hover lives in the icon halo alone; both opacities gated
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
                "circle-opacity": [
                    "case",
                    ["boolean", ["feature-state", "selected"], False],
                    1,
                    0,
                ],
                "circle-stroke-opacity": [
                    "case",
                    ["boolean", ["feature-state", "selected"], False],
                    1,
                    0,
                ],
                "circle-stroke-color": _TRANSPORT_SELECTED_RING,
                "circle-stroke-width": [
                    "interpolate",
                    ["linear"],
                    ["zoom"],
                    14,
                    1.5,
                    19,
                    2.5,
                ],
                "circle-radius": [
                    "interpolate",
                    ["linear"],
                    ["zoom"],
                    14,
                    10,
                    16,
                    12,
                    19,
                    15,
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
        return [plate, twin]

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
                            0.28,
                            14,
                            0.35,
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
    doc["layers"] = layers
    # the twins' manifest — what the frontend reads instead of guessing
    doc["metadata"] = _selected_twins_metadata(layers)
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
    minzoom: int | str,
    filt: list[Any],
    ring: Any,
    radius: tuple[float, ...],
) -> dict[str, Any]:
    """Selection plate of a PASSIVE presence icon (owner 2026-11-27: a
    selected presence icon gets the same ring a selected overlay icon
    gets — the toggle itself stays off). ``minzoom`` is the icon floor —
    or, in a style template, its ``{{layer.…}}`` token.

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
        "minzoom": minzoom,
        "filter": filt,
        "paint": {
            "circle-blur": 0,
            "circle-color": "#ffffff",
            "circle-opacity": [
                "case",
                ["boolean", ["feature-state", "selected"], False],
                1,
                0,
            ],
            # stroke opacity MUST be gated separately — it defaults to 1
            # and renders for EVERY feature regardless of circle-opacity
            "circle-stroke-opacity": [
                "case",
                ["boolean", ["feature-state", "selected"], False],
                1,
                0,
            ],
            "circle-stroke-color": ring,
            "circle-stroke-width": [
                "interpolate",
                ["linear"],
                ["zoom"],
                14,
                1.5,
                19,
                2.5,
            ],
            "circle-radius": [
                "interpolate",
                ["linear"],
                ["zoom"],
                *radius,
            ],
        },
    }


def transport_presence_style(colors: dict[str, str] | None = None) -> dict[str, Any]:
    """The transport family's PASSIVE basemap presence (``role=presence``).

    "My POIs, not the basemap's" (owner 2026-11-17): stations show in
    the Wodore vector basemaps when the interactive overlay is OFF —
    zoomed-in only (icons z14, names z15: the overlay's own icon and
    label floors, so a station looks the same whether the overlay is
    on or off) — replacing the basemaps' native transit POIs (OFM
    ``poi_transit``, MTK ``wd-station*``: both removed). The style
    endpoint composes the row's document into basemap documents at
    SERVE time (api.basemap_composition; admin edits survive) and the
    CI dump composes the same way, so the validated document is the
    served document.

    Placement: directly below the keeper-label band — icons behind
    every label from the first keeper layer up (place and peak labels
    from rank 3, water labels from rank 3); road, park, contour and
    rank-4/5 place/water labels yield to them. A selection
    plate under the icon, with its icon twin
    (:func:`_selected_icon_twin`), gives a selected passive station the
    same ring a selected overlay station gets — raised on top like an
    overlay's. While the overlay is on it
    replaces the presence (the frontend hides the family's
    ``wd-basemap-transit-*`` namespace — the legacy alias of this
    family's prefix).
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

    # plate, twin, icon, labels: the twin is DERIVED from the icon
    # layer (:func:`_selected_icon_twin` — the same ladder, so the two
    # cannot drift apart) and sits right after its plate; the icon
    # always draws over the plate, the twin over both when raised.
    plate: dict[str, Any] = _presence_plate(
        layer_id=f"{_TRANSPORT_BASEMAP_PREFIX}-stations-selected",
        source="wd-basemap-transitland-stops",
        source_layer="stops",
        minzoom=14,
        # the icon layer's own filter
        filt=["==", ["get", "location_type"], 1],
        # the overlay plate's ring and its exact radius ladder —
        # same icon size (0.35 at z14), so the same ring
        ring=_TRANSPORT_SELECTED_RING,
        radius=(14, 10, 16, 12, 19, 15),
    )
    icons: dict[str, Any] = {
        # stations only — the interchange hierarchy reads even
        # without the overlay. Presence floors MATCH the
        # overlay's icon band (icons z14, names z15) so a
        # station looks the same zoomed in whether the overlay
        # is on or off; before, the passive presence came a
        # zoom earlier than the overlay (owner 2026-11-26:
        # "basemap transport icons are coming too early").
        "id": f"{_TRANSPORT_BASEMAP_PREFIX}-stations",
        "type": "symbol",
        "source": "wd-basemap-transitland-stops",
        "source-layer": "stops",
        "minzoom": 14,
        "filter": ["==", ["get", "location_type"], 1],
        "layout": {
            "icon-image": icon_image,
            "icon-size": [
                "interpolate",
                ["linear"],
                ["zoom"],
                14,
                0.35,
                17,
                0.5,
            ],
            # ICONS ALWAYS DRAW — AND CLAIM SPACE. Transitland
            # types bus stops as ``location_type`` 1 too — 46
            # "stations" within one z14 tile around Interlaken
            # Ost — and a collision-active icon was culled down
            # to 5 placed (owner report: the main station losing
            # to a bus stop). allow-overlap: no icon is ever
            # culled, by another icon or by a label. NO
            # ignore-placement (owner 2026-11-27: "icon is behind
            # label of street"): the icon takes collision space,
            # so the minor labels placed after it — the block
            # sits right below the keeper band — yield to it,
            # exactly like the interactive overlay's icons. The
            # major city/peak labels are placed before it and
            # still paint over it.
            "icon-allow-overlap": True,
        },
        "paint": {
            "icon-color": _transport_color_expr(palette, subset=True),
            "icon-halo-color": "#ffffff",
            "icon-halo-width": _size_ladder(_AMENITY_HALO_STOPS),
            "icon-halo-blur": 0,
        },
    }
    layers: list[dict[str, Any]] = [
        plate,
        _selected_icon_twin(
            plate=plate, icon_layer=icons, id_property=ONESTOP_ID_PROPERTY
        ),
        icons,
    ]
    return {
        # A PRESENCE-layer style document (role=presence row, one per
        # family, composed into the basemaps linked to it): spec-legal
        # root keys only — the layer IDS carry the always-replace
        # namespace (wd-basemap-transit-*), and compose_basemap_style
        # places it directly below the keeper-label band (a presence
        # block never carries a slot).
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
                "minzoom": 11,
                "maxzoom": 14,
                # The SAME stable identity the interactive overlay
                # promotes: a click on a passive station icon must
                # resolve to the same place the overlay's popup opens
                # (feature.id = onestop_id, not the geometry index).
                "promoteId": "onestop_id",
            }
        },
        "layers": [
            *layers,
            {
                # the station NAME — decoration that still claims its
                # space: the block sits right below the keeper band, so
                # the minor labels (roads, water, lesser places) placed
                # after it yield to a name too, as they do to the
                # overlay's labels. No icon is ever evicted by a name —
                # icons always draw (allow-overlap above). Names declutter
                # each other; rail/metro stations sort FIRST so their
                # names win a crowded tile over bus-stop "stations".
                "id": f"{_TRANSPORT_BASEMAP_PREFIX}-stations-label",
                "type": "symbol",
                "source": "wd-basemap-transitland-stops",
                "source-layer": "stops",
                # names one zoom LATER than the icons, and at the
                # overlay's label floor (owner: "show basemap transport
                # labels later")
                "minzoom": 15,
                "filter": ["==", ["get", "location_type"], 1],
                "layout": {
                    "text-field": ["coalesce", ["get", "stop_name"], ""],
                    "text-font": ["Barlow Semi Condensed Regular", "Noto Sans Regular"],
                    "text-size": [
                        "interpolate",
                        ["linear"],
                        ["zoom"],
                        15,
                        10,
                        17,
                        12,
                    ],
                    "text-anchor": "left",
                    "text-offset": [0.9, 0],
                    # FULL profile only (symbol-sort-key is outside the
                    # subset whitelist): rail (2) / metro (1) stations
                    # before tram (0) before everything else
                    # (a mode is "present" when ANY of its four
                    # delimiter-position checks matches — see
                    # _route_type_conditions)
                    "symbol-sort-key": [
                        "case",
                        [
                            "any",
                            *_route_type_conditions(2, subset=True),
                            *_route_type_conditions(1, subset=True),
                        ],
                        0,
                        ["any", *_route_type_conditions(0, subset=True)],
                        1,
                        2,
                    ],
                },
                "paint": {
                    "text-color": "hsla(220, 14%, 42%, 1)",
                    "text-halo-blur": 0.5,
                    "text-halo-color": "rgba(242, 247, 244, 0.9)",
                    "text-halo-width": 1,
                },
            },
        ],
        # the twins' manifest — what the frontend reads instead of
        # guessing twins by suffix (merged into the basemaps this
        # block composes into by compose_basemap_style)
        "metadata": _selected_twins_metadata(layers),
    }


def accommodations_presence_style() -> dict[str, Any]:
    """The accommodations family's PASSIVE basemap presence.

    Owner contract (2026-11-23): zoomed-in only (z10 floor — later
    than the interactive overlay's z5 clusters), ALWAYS the mono icon
    in the category color (SDF tint, no per-kind icon art), name
    labels from z15. Icons always draw and never claim space — the
    accommodations overlay's own 2026-11-23 exemption, mirrored (the
    transport presence claims instead, like ITS overlay). The block is
    composed directly below the keeper-label band — labels from the
    first keeper layer up stay on top, the rest yield (see
    compose_basemap_style). The layer ids carry the always-replace
    namespace the
    frontend hides while the interactive overlay is toggled on. The
    selection plate has its icon twin (:func:`_selected_icon_twin`) and
    the document its ``wd:selected_twins`` manifest.
    """
    prefix = presence_layer_prefix("accommodations")
    # plate, twin, icon, labels: the twin is DERIVED from the icon
    # layer (:func:`_selected_icon_twin` — the same ladder, so the two
    # cannot drift apart) and sits right after its plate; the icon
    # always draws over the plate, the twin over both when raised.
    plate: dict[str, Any] = _presence_plate(
        layer_id=f"{prefix}selected",
        source="wd-basemap-accommodations",
        source_layer="geoplaces",
        minzoom=10,
        # the icons layer's own unclustered filter
        filt=["<=", ["get", "count"], 1],
        # the overlay plate's ring: the icon's category color
        # (feature-state color), the fixed fallback
        ring=[
            "case",
            ["to-boolean", ["feature-state", "color"]],
            ["feature-state", "color"],
            "#2673bf",
        ],
        # the overlay plate's ladder is cut for its large icons;
        # these icons are 0.22 → 0.38, so ~28 px per unit of
        # icon-size (the transport plate's ratio) gives the ring
        radius=(10, 6.5, 13, 8.5, 16, 11, 20, 13),
    )
    icons: dict[str, Any] = {
        "//#id": "z10+ mono icons in the category color — "
        "ALWAYS drawn (allow-overlap + ignore-placement: a "
        "collision-active icon was culled by its neighbours "
        "when zoomed in; an icon never claims space either, so "
        "it evicts nothing — the accommodations overlay's own "
        "2026-11-23 exemption, mirrored; the transport presence "
        "claims instead, like ITS overlay). Names live in the "
        "label layer",
        "id": f"{prefix}icons",
        "type": "symbol",
        "source": "wd-basemap-accommodations",
        "source-layer": "geoplaces",
        "minzoom": 10,
        "filter": ["<=", ["get", "count"], 1],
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
            "icon-size": [
                "interpolate",
                ["linear"],
                ["zoom"],
                10,
                0.22,
                13,
                0.3,
                16,
                0.38,
            ],
            "icon-allow-overlap": True,
            "icon-ignore-placement": True,
        },
        "paint": {
            "icon-color": [
                "coalesce",
                ["get", "color"],
                "#718096",
            ],
            "icon-halo-color": "#ffffff",
            "icon-halo-width": _size_ladder(_AMENITY_HALO_STOPS),
            "icon-halo-blur": 0,
        },
    }
    layers: list[dict[str, Any]] = [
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
                "minzoom": 5,
                "maxzoom": 14,
                # same stable identity as the interactive overlay
                "promoteId": "slug",
            }
        },
        "layers": [
            *layers,
            {
                "//#id": "names from z15 — importance-sorted so the "
                "notable places win; they claim their space (minor "
                "labels yield) and declutter each other; no icon is "
                "ever evicted by a name (icons always draw)",
                "id": f"{prefix}labels",
                "type": "symbol",
                "source": "wd-basemap-accommodations",
                "source-layer": "geoplaces",
                "minzoom": 15,
                "filter": ["<=", ["get", "count"], 1],
                "layout": {
                    "text-field": ["coalesce", ["get", "name"], ""],
                    "text-font": [
                        "Barlow Semi Condensed Regular",
                        "Noto Sans Regular",
                    ],
                    "text-size": [
                        "interpolate",
                        ["linear"],
                        ["zoom"],
                        15,
                        10,
                        17,
                        12,
                    ],
                    "text-anchor": "left",
                    "text-offset": [0.9, 0],
                    # ascending sort with negated importance → the
                    # MOST important places first → they win collision
                    "symbol-sort-key": ["-", 0, ["get", "importance"]],
                },
                "paint": {
                    "text-color": "hsla(220, 14%, 42%, 1)",
                    "text-halo-blur": 0.5,
                    "text-halo-color": "rgba(242, 247, 244, 0.9)",
                    "text-halo-width": 1,
                },
            },
        ],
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
# peak labels FIRST (under everything). Its fixture moves the four peak
# layers up next to the city labels: immediately before label_village in
# the layer list, so they draw UNDER the village, town and city labels
# and over everything below. The band knows the Liberty peak ids, and
# "before the first keeper layer" means the same thing there as in the
# MTK basemaps (owner 2026-11-28: presence drew under every label on the
# fallback).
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


#: Bump on EVERY change to how a basemap is composed from its rows —
#: compose_basemap_style, the keeper band above, a presence style's
#: layer structure. api.basemap_composition folds it into the style
#: version token and the body-cache digest, so a composition change
#: rotates ``?v=`` even when no row's data changed (otherwise an
#: immutable URL could serve the previous stacking for up to a year).
#: Same pattern as the tile sources' ``revision`` (tile_assets.py).
STYLE_COMPOSITION_REVISION = (
    4  # 4: presence selection twins + the merged wd:selected_twins manifest
)


def keeper_label_index(layers: list[dict[str, Any]]) -> int | None:
    """Index of the FIRST keeper-label layer in a style's layer list.

    The bottom of the band a POI block must stay below — ``None`` when
    the style has no keeper labels (raster/external basemaps).
    """
    return next(
        (
            index
            for index, layer in enumerate(layers)
            if str(layer.get("id", "")).startswith(KEEPER_LABEL_PREFIXES)
        ),
        None,
    )


def compose_basemap_style(
    doc: dict[str, Any],
    blocks: list[dict[str, Any]],
    anchors: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Merge overlay basemap blocks into a basemap style document.

    Generic serve/dump-time composition (owner 2026-11-17, slot
    anchors 2026-11-18):

    * sprite entries append (deduped by id — a basemap's own ids win);
    * sources merge (existing ids win);
    * each block inserts before its SLOT's anchor —
      ``anchors[block["slot"]]["before"]``, the SAME insertion-point
      system the frontend uses for overlays (one mechanism, no
      per-basemap name lists in the block). No anchor for the slot (the
      presence rows carry none): directly BELOW the keeper-label band
      (``KEEPER_LABEL_PREFIXES``) — where the frontend places interactive
      overlays, so a passive presence reads like its overlay (owner
      2026-11-27: a station icon hid behind a street name). The band
      starts at the FIRST keeper layer in style order — in the MTK
      basemaps ``place_peak_label_rank_3``: everything above that index
      (place and peak labels from rank 3 up, there also the water labels
      from rank 3 up) is placed before the icons and stays on top;
      everything in between moves below them — roads, paths, parks,
      contour labels, place and water ranks 4–5. No keeper labels
      (external basemap): before the first symbol layer carrying a
      ``text-field`` (the label band — POIs belong there); no symbols
      at all: append.
    * the blocks' ``wd:selected_twins`` manifests
      (:data:`SELECTED_TWINS_METADATA_KEY`) append to the basemap's own,
      in block order — the composed document lists every selection twin
      it carries (the frontend raises a selected presence icon like an
      overlay's). A block without the key contributes nothing; a
      basemap without twins of its own gains the key only when a block
      brings one.

    The caller passes a copy; this mutates and returns ``doc``.
    """
    for block in blocks:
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
        index: int | None = None
        slot = block.get("slot")
        if slot and isinstance(anchors, dict):
            slot_anchor = anchors.get(slot)
            if isinstance(slot_anchor, dict) and slot_anchor.get("before"):
                ids = [layer.get("id") for layer in doc["layers"]]
                if slot_anchor["before"] in ids:
                    index = ids.index(slot_anchor["before"])
        if index is None:
            # keeper band first, then the label band (see docstring)
            keeper = keeper_label_index(doc["layers"])
            if keeper is not None:
                index = keeper
        if index is None:
            # label-band fallback: first symbol layer with a text field
            for i, layer in enumerate(doc["layers"]):
                if layer.get("type") == "symbol" and "text-field" in (
                    layer.get("layout") or {}
                ):
                    index = i
                    break
        if index is None:
            doc["layers"].extend(deepcopy(layers))
        else:
            doc["layers"][index:index] = deepcopy(layers)
        twins = document_twins(block)
        if twins:
            _append_selected_twins(doc, twins)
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
