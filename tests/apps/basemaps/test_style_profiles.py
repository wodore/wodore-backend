"""Style profiles (full/subset): whitelist walker, resolution, tagging.

Covers the openspec change ``style-profiles-subset``:

* the pure-Python subset walker (acceptance: the served raster overlays,
  transport-stops-like circle styling; rejection: everything outside the
  v0.1 whitelist, path-precise),
* the model contract — ``(slug, spec, profile)`` uniqueness, rules
  ``version`` requirements, ``clean()`` gating, the ``config.clustering``
  shape check,
* ``pick_variant``'s 2D walk (tier respected before format richness;
  subset clients never receive full variants; omitted = today's
  profile-agnostic behavior),
* the one-time seed tagging + REAL seed gating (``update_or_create``
  bypasses ``clean()`` — the upsert calls the walker directly),
* the API surface — additive ``profile``/``version`` payload fields, the
  ``?profile=`` capability param, ``style_url`` byte-compat (no
  ``profile=`` param when the request carried none), distinct ETags per
  profile, and the ``validate_map_styles`` CI sweep.
"""

from __future__ import annotations

import io
import itertools
import json
import subprocess
from collections.abc import Generator
from copy import deepcopy
from types import SimpleNamespace
from typing import Any

import pytest

from tests.apps.basemaps.test_amenity_overlays import eval_paint

from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import IntegrityError
from django.test import Client, SimpleTestCase

from server.apps.basemaps import validation
from server.apps.basemaps.api import CATALOG_VERSION_CACHE_KEY, STYLE_BODIES_EPOCH_KEY
from server.apps.basemaps.management.commands.dump_map_styles import (
    Command as DumpCommand,
)
from server.apps.basemaps.management.commands.map_seed import (
    STYLE_SPEC_VERSION,
    Command,
)
from server.apps.basemaps.models import MapCoverage, MapLayer
from server.apps.basemaps.resolution import style_endpoint_url
from server.apps.basemaps.seed_lib import (
    ACCOMMODATIONS_STYLE,
    ACCOMMODATIONS_STYLE_SUBSET,
    HUTS_STYLE,
    HUTS_STYLE_SUBSET,
    TRANSPORT_STYLE,
    TRANSPORT_STYLE_SUBSET,
    raster_style,
    swisstopo_overlay_style,
)
from server.apps.basemaps.validation import (
    SUBSET_REVISION,
    StyleValidationError,
    validate_clustering_config,
    validate_subset_style,
)

#: A raster overlay within the whitelist as-authored (the seeded shape).
SUBSET_RASTER: dict[str, Any] = {
    "version": 8,
    "name": "test-raster",
    "sources": {
        "wd-test": {
            "type": "raster",
            "tiles": ["https://tiles.example.org/test/{z}/{x}/{y}.png"],
            "tileSize": 256,
            "maxzoom": 16,
        }
    },
    "glyphs": "https://tiles.example.org/font/{fontstack}/{range}",
    "layers": [
        {
            "id": "wd-test",
            "type": "raster",
            "source": "wd-test",
            "minzoom": 8,
            "paint": {"raster-opacity": "{{test.opacity}}"},
        }
    ],
}

#: A full-only style — feature-state paint is explicitly outside v0.1.
FULL_CIRCLE: dict[str, Any] = {
    "version": 8,
    "name": "test-circle",
    "sources": {"pts": {"type": "geojson", "data": "https://example.org/pts.geojson"}},
    "layers": [
        {
            "id": "pts",
            "type": "circle",
            "source": "pts",
            "paint": {"circle-color": ["feature-state", "color"]},
        }
    ],
}

FILL_STYLE: dict[str, Any] = {
    "version": 8,
    "name": "fill",
    "sources": {"x": {"type": "geojson", "data": "https://example.org/x.geojson"}},
    "layers": [{"id": "x", "type": "fill", "source": "x"}],
}

CLUSTERING_CONFIG: dict[str, Any] = {
    "enabled": True,
    "source": "wd-huts",
    "groupByProperty": "type_standard_slug",
    "radius": 48,
    "maxZoom": 10,
    "bubble": {
        "colorProperty": "type_standard_color",
        "iconProperty": "type_standard_identifier",
        "countProperty": "point_count",
    },
}


def _circle_subset() -> dict[str, Any]:
    """transport-stops-shape: case/in/get color + zoom-interpolate."""
    return {
        "version": 8,
        "name": "stops",
        "sources": {
            "stops": {"type": "geojson", "data": "https://example.org/stops.geojson"}
        },
        "glyphs": "https://tiles.example.org/font/{fontstack}/{range}",
        "layers": [
            {
                "id": "stops",
                "type": "circle",
                "source": "stops",
                "paint": {
                    "circle-color": [
                        "case",
                        ["in", "train", ["get", "types"]],
                        "#C60018",
                        ["in", "bus", ["get", "types"]],
                        "#2d327d",
                        "#0079C7",
                    ],
                    "circle-radius": [
                        "interpolate",
                        ["linear"],
                        ["zoom"],
                        7,
                        3,
                        16,
                        9,
                    ],
                },
            }
        ],
    }


def _occupation_subset() -> dict[str, Any]:
    """wd-huts-occupation-shape: circle-color as a match on a property."""
    return {
        "version": 8,
        "name": "occupation",
        "sources": {
            "wd-bookings": {
                "type": "vector",
                "tiles": ["https://tiles.example.org/availability/{z}/{x}/{y}.mlt"],
                "encoding": "mlt",
                "minzoom": 5,
                "maxzoom": 9,
            }
        },
        "layers": [
            {
                "id": "wd-huts-occupation",
                "type": "circle",
                "source": "wd-bookings",
                "source-layer": "availability",
                "paint": {
                    "circle-color": [
                        "match",
                        ["get", "d0_status"],
                        "available",
                        "#346751",
                        "full",
                        "#C60018",
                        "#888888",
                    ]
                },
            }
        ],
    }


# ── Walker (pure functions) ───────────────────────────────────────────


class SubsetWalkerAccepts(SimpleTestCase):
    def test_seeded_raster_overlay_style_passes(self) -> None:
        validate_subset_style(
            raster_style(
                "mtb",
                ["https://tile.waymarkedtrails.org/mtb/{z}/{x}/{y}.png"],
                opacity_token="mtb.opacity",
            )
        )

    def test_seeded_swisstopo_overlay_style_passes(self) -> None:
        validate_subset_style(
            swisstopo_overlay_style(
                "ch.swisstopo.swisstlm3d-wanderwege",
                "ch.swisstopo.swisstlm3d-wanderwege",
                opacity_token="hiking.opacity",
            )
        )

    def test_transport_stops_circle_shape_passes(self) -> None:
        validate_subset_style(_circle_subset())

    def test_occupation_match_shape_passes(self) -> None:
        validate_subset_style(_occupation_subset())

    def test_symbol_icon_simple_text_passes(self) -> None:
        style = deepcopy(SUBSET_RASTER)
        style["sprite"] = "https://tiles.example.org/sprite/wd"
        style["layers"] = [
            {
                "id": "sym",
                "type": "symbol",
                "source": "wd-test",
                "layout": {
                    "icon-image": "mono/accommodation.hut",
                    "icon-size": 1.2,
                    "icon-allow-overlap": True,
                    "text-field": ["get", "name"],
                    "text-font": ["Noto Sans Regular"],
                    "text-size": 12,
                },
                "paint": {"icon-opacity": ["case", ["has", "open"], 1.0, 0.5]},
            }
        ]
        validate_subset_style(style)

    def test_vector_encoding_mlt_passes(self) -> None:
        validate_subset_style(_occupation_subset())

    def test_transport_stops_style_passes_walker(self) -> None:
        """The subset twin is walker-clean by construction; the FULL
        document is not (feature-state, halo paints — by design, the
        accommodations pattern)."""
        validate_subset_style(TRANSPORT_STYLE_SUBSET)

    def test_huts_subset_twin_passes_walker(self) -> None:
        """The huts twin (availability disc + trimmed symbol) is
        walker-clean; the FULL document still fails — day-strip
        concat/image/to-string, the feature-state selection circle and
        the text-field ``>`` comparison are all outside v0.1."""
        validate_subset_style(HUTS_STYLE_SUBSET)
        with pytest.raises(StyleValidationError):
            validate_subset_style(HUTS_STYLE)

    def test_accommodations_subset_twin_passes_walker(self) -> None:
        """The geoplaces accommodations twin (cluster bubbles + tinted
        fallback icon) is walker-clean; the FULL document fails on the
        icon ladder (concat/image/coalesce), the count labels
        (to-string) and the feature-state selection circle."""
        validate_subset_style(ACCOMMODATIONS_STYLE_SUBSET)
        with pytest.raises(StyleValidationError):
            validate_subset_style(ACCOMMODATIONS_STYLE)

    def test_accommodations_source_mlt_pairing(self) -> None:
        """The accommodations tiles template carries a query string
        AFTER the ``.mlt`` suffix (cluster/filter params) — the pairing
        contract (.mlt path ⇒ ``encoding: mlt``) must hold, and the
        function-source URL params must survive resolution."""
        source = ACCOMMODATIONS_STYLE["sources"]["wd-accommodations"]
        template = source["tiles"][0]
        assert template.split("?", 1)[0].endswith(".mlt")
        assert source["encoding"] == "mlt"
        assert "category_tree=accommodation" in template
        # popup props ride the fields list (tile-function opt-in,
        # migration geometries.0077): elevation + category_identifier
        assert "category_identifier" in template
        assert "elevation" in template

    def test_equality_operator_with_nested_get_passes(self) -> None:
        """``==`` is whitelisted but NOT identifier-shaped — it must be
        honored via the operator list (review fix #1), with nested
        expression operands still walked."""
        style = deepcopy(_circle_subset())
        style["layers"][0]["paint"]["circle-opacity"] = [
            "case",
            ["==", ["get", "kind"], "station"],
            1,
            ["==", ["get", "kind"], "halt"],
            0.6,
            0.3,
        ]
        validate_subset_style(style)

    def test_match_with_label_set_passes(self) -> None:
        """``match`` labels may be literal scalar arrays — the operator-shape
        heuristic must not misread ``["residential", …]`` as an expression
        head (review fix #3)."""
        style = deepcopy(_circle_subset())
        style["layers"][0]["paint"]["circle-color"] = [
            "match",
            ["get", "road_class"],
            ["residential", "service"],
            "#cccccc",
            "trunk",
            "#ff0000",
            "#888888",
        ]
        validate_subset_style(style)

    def test_in_with_literal_set_haystack_passes(self) -> None:
        """``in`` haystacks may be literal scalar arrays too (expression
        haystacks like transport-stops' stay expression-checked)."""
        style = deepcopy(_circle_subset())
        style["layers"][0]["paint"]["circle-color"] = [
            "case",
            ["in", ["get", "kind"], ["bus", "tram"]],
            "#2d327d",
            "#0079C7",
        ]
        validate_subset_style(style)

    def test_clustered_transport_subset_shape_passes(self) -> None:
        """Clustering bits the subset whitelist admits for the fallback:
        geojson ``cluster*`` source keys, the layer ``filter`` key
        (including ``!``), ``>`` comparisons and interpolate on a
        ``['get', '<property>']`` input (cluster bubble sizing)."""
        style = deepcopy(_circle_subset())
        style["sources"]["stops"] = {
            "type": "geojson",
            "data": "https://example.org/stops.geojson",
            "cluster": True,
            "clusterMaxZoom": 6,
            "clusterRadius": 20,
            "clusterProperties": {
                "train_count": ["+", ["case", ["in", "train", ["get", "types"]], 1, 0]],
            },
        }
        style["layers"][0]["filter"] = ["!", ["has", "point_count"]]
        style["layers"][0]["paint"]["circle-color"] = [
            "case",
            [">", ["get", "train_count"], 0],
            "#C60018",
            "#0079C7",
        ]
        style["layers"][0]["paint"]["circle-radius"] = [
            "interpolate",
            ["linear"],
            ["get", "point_count"],
            2,
            5,
            100,
            10,
        ]
        validate_subset_style(style)


class SubsetWalkerRejects(SimpleTestCase):
    def _reject(self, style: dict[str, Any], match: str) -> None:
        with pytest.raises(StyleValidationError, match=match):
            validate_subset_style(style)

    def test_fill_layer_rejected(self) -> None:
        self._reject(FILL_STYLE, r"layers\[0\]\.type")

    def test_feature_state_rejected(self) -> None:
        self._reject(FULL_CIRCLE, r"feature-state")

    def test_image_expression_rejected(self) -> None:
        style = deepcopy(SUBSET_RASTER)
        style["layers"][0]["type"] = "symbol"
        style["layers"][0]["layout"] = {"icon-image": ["image", "x"]}
        self._reject(style, r"operator 'image'")

    def test_non_zoom_interpolate_rejected(self) -> None:
        """Interpolate on an arbitrary EXPRESSION input stays out —
        only ['zoom'] and ['get', '<property>'] are whitelisted."""
        style = deepcopy(_circle_subset())
        style["layers"][0]["paint"]["circle-radius"] = [
            "interpolate",
            ["linear"],
            [">", ["get", "population"], 0],
            0,
            2,
            100000,
            10,
        ]
        self._reject(style, r"interpolate input must be \['zoom'\] or \['get'")

    def test_interpolate_nested_expression_input_rejected(self) -> None:
        """The widened interpolate input admits ONLY ['zoom'] and
        ['get', '<literal property>'] — a nested expression input stays
        out."""
        style = deepcopy(_circle_subset())
        style["layers"][0]["paint"]["circle-radius"] = [
            "interpolate",
            ["linear"],
            ["get", ["get", "prop"]],
            0,
            2,
            10,
            10,
        ]
        self._reject(style, r"interpolate input must be")

    def test_filter_with_non_whitelisted_operator_rejected(self) -> None:
        """``!=`` is not whitelisted — the filter array is not
        expression-headed, so the walker reads it as a literal array and
        rejects the nested expression entry."""
        style = deepcopy(_circle_subset())
        style["layers"][0]["filter"] = ["!=", ["get", "kind"], "station"]
        self._reject(style, r"literal array entries must be scalars")

    def test_promote_id_source_key_rejected(self) -> None:
        style = deepcopy(_circle_subset())
        style["sources"]["stops"]["promoteId"] = "id"
        self._reject(style, r"sources\.stops\.promoteId")

    def test_vector_tilejson_url_rejected(self) -> None:
        style = deepcopy(_occupation_subset())
        style["sources"]["wd-bookings"] = {
            "type": "vector",
            "url": "https://tiles.example.org/huts.json",
        }
        self._reject(style, r"sources\.wd-bookings\.url")

    def test_wrong_encoding_value_rejected(self) -> None:
        style = deepcopy(_occupation_subset())
        style["sources"]["wd-bookings"]["encoding"] = "mvt"
        self._reject(style, r"encoding")

    def test_layout_visibility_rejected(self) -> None:
        style = deepcopy(_circle_subset())
        style["layers"][0]["layout"] = {"visibility": "visible"}
        self._reject(style, r"layout\.visibility")

    def test_top_level_terrain_rejected(self) -> None:
        style = deepcopy(SUBSET_RASTER)
        style["terrain"] = {"source": "wd-test", "exaggeration": 1}
        self._reject(style, r"terrain")

    def test_geojson_inline_data_rejected(self) -> None:
        style = deepcopy(_circle_subset())
        style["sources"]["stops"]["data"] = {"type": "FeatureCollection"}
        self._reject(style, r"data")


class TransportVectorContractTests(SimpleTestCase):
    """transport-stops on Transitland vector tiles (Martin passthrough,
    MLT URL space): the style contract beyond the generic walker.

    * FULL row + subset twin (accommodations pattern): the full
      document carries the hut-style look — SDF sprite icons tinted
      by the stop's mode color, white halo ladder, hover halo recolor,
      selected plate + ring (feature-state is subset-forbidden); the
      twin is the previous single subset document (plain sprite,
      no halo/hover) for Leaflet fallback sessions.
    * one vector source — the Martin proxy of the Transitland stops
      tileset — on the explicit ``.mlt`` URL space with the MapLibre
      decoder marker (pairing contract: a ``.mlt`` template always ships
      with ``encoding: mlt``), z11–z14 (upstream ceiling; nothing
      renders below z11 — owner decision), no clustering keys anywhere
      (vector tiles sample server-side).
    * a circle layer (z11–z13.99, small, category-colored in the
      seed_lib.TRANSPORT_MODES priority order) hand over to a mono-icon
      symbol layer at z14 (per-mode sprite names where the category tree
      carries a symbol, the generic root silhouette otherwise).
    """

    def test_source_is_mlt_vector_via_martin(self) -> None:
        src = TRANSPORT_STYLE_SUBSET["sources"]["transitland_stops"]
        assert src["type"] == "vector"
        assert src["tiles"] == [
            "{{env:MARTIN_TILE_URL}}/transitland_stops/{z}/{x}/{y}.mlt"
        ]
        # pairing contract (tested for wd-huts/wd-bookings too): a .mlt
        # tiles template always ships with the decoder marker
        assert src["encoding"] == "mlt"
        # z11 = the owner-set floor (nothing renders below); z14 = the
        # Transitland ceiling (deeper zooms overzoom client-side)
        assert src["minzoom"] == 11
        assert src["maxzoom"] == 14
        # no full-only keys in the twin — the fallback document stays
        # Leaflet-renderable end to end
        assert set(src) == {"type", "tiles", "encoding", "minzoom", "maxzoom"}

    def test_sprite_pack_referenced_for_the_icons(self) -> None:
        from server.apps.basemaps.seed_lib import (
            TRANSPORT_ICON_FALLBACK,
            TRANSPORT_ICONS,
            TRANSPORT_SPRITE_ID,
        )

        # OWN sprite id, unique per layer: frontend sprite ids are
        # add-once (first URL wins) — a shared "wd" id let the huts
        # pack shadow this one and the icons silently resolved to
        # nothing (stops vanished at z14+). Every icon name must carry
        # exactly this id's prefix.
        assert TRANSPORT_SPRITE_ID == "wd-transport"
        assert TRANSPORT_SPRITE_ID != "wd"
        # FULL: the SDF pack — runtime-tintable mono silhouettes
        # (icon-color only works on SDF icons; non-SDF renders black)
        assert TRANSPORT_STYLE["sprite"] == [
            {
                "id": TRANSPORT_SPRITE_ID,
                "url": "{{env:MARTIN_TILE_URL}}/sdf_sprite/transport",
            }
        ]
        # TWIN: the regular sprite pack — the fallback renderer cannot
        # tint SDF icons
        assert TRANSPORT_STYLE_SUBSET["sprite"] == [
            {
                "id": TRANSPORT_SPRITE_ID,
                "url": "{{env:MARTIN_TILE_URL}}/sprite/transport",
            }
        ]
        # per-mode icons only for modes with a category symbol, the
        # group's own silhouette as fallback
        assert set(TRANSPORT_ICONS) == {
            "rail",
            "tram",
            "metro",
            "ferry",
            "bus",
        }
        prefix = TRANSPORT_SPRITE_ID + ":"
        assert all(icon.startswith(prefix) for icon in TRANSPORT_ICONS.values())
        assert TRANSPORT_ICON_FALLBACK == prefix + "mono/transport.transport"

    def test_primitives_layer_contract(self) -> None:
        """z11–z13.99 renders PRIMITIVE mode markers, not anonymous dots
        (owner 2026-11-17) — one marker per stop group, collision-active."""
        from server.apps.basemaps.seed_lib import (
            TRANSPORT_MODES,
            TRANSPORT_PRIMITIVE_FALLBACK,
            TRANSPORT_PRIMITIVES,
        )

        band = TRANSPORT_STYLE_SUBSET["layers"][0]
        assert band["id"] == "transport-stops-primitives"
        assert band["type"] == "symbol"
        assert band["source-layer"] == "stops"
        assert band["minzoom"] == 11
        assert band["maxzoom"] == 14  # exclusive: mono icons take over
        assert band["filter"] == [
            "case",
            ["==", ["get", "location_type"], 1],
            True,
            ["!", ["has", "parent_station"]],
            True,
            False,
        ]
        # per-mode primitive sprite names in TRANSPORT_MODES priority
        # order, the root primitive as the fallback — literal names
        # (concat is not subset-whitelisted). Flat case: seven
        # delimiter-position needles per mode (values repeat 7×: the MVT
        # and the MLT serialization of the property)
        expr = band["layout"]["icon-image"]
        assert expr[0] == "case"
        assert expr[2:-1:2] == [
            TRANSPORT_PRIMITIVES[s]
            for s, _ in TRANSPORT_MODES
            for _ in range(ROUTE_NEEDLES)
        ]
        assert expr[-1] == TRANSPORT_PRIMITIVE_FALLBACK
        # collision-active: NO allow-overlap (the loser hides instead of
        # stacking — owner 2026-11-17)
        assert "icon-allow-overlap" not in band["layout"]
        # small: z11 0.14 → z13 0.22 (48px primitives → 6.7–10.6px;
        # 0.16 → 0.28 before 2026-12-24 "icons smaller")
        size = band["layout"]["icon-size"]
        assert size[3] == 11 and size[4] == 0.14
        assert size[5] == 13 and size[6] == 0.22

    def test_icon_layer_contract(self) -> None:
        """Stations reveal their mono glyph a zoom early (z13); the
        neighborhood band follows at z14; platform detail from z17
        (exclusive handover). The neighborhood band is collision-active
        (no allow-overlap) — platforms keep overlap (they cluster)."""
        by_id = {l["id"]: l for l in TRANSPORT_STYLE_SUBSET["layers"]}

        stations = by_id["transport-stops-icons-stations"]
        assert stations["type"] == "symbol"
        assert stations["minzoom"] == 13
        assert stations["maxzoom"] == 14
        # STATIONS only — the interchange hierarchy gets the mono glyph
        # while plain stops are still primitives
        assert stations["filter"] == ["==", ["get", "location_type"], 1]
        assert "icon-allow-overlap" not in stations["layout"]

        group = by_id["transport-stops-icons"]
        assert group["minzoom"] == 14
        assert group["maxzoom"] == 17
        # one icon per stop group at neighborhood zooms (same filter as
        # the primitives band)
        assert group["filter"] == by_id["transport-stops-primitives"]["filter"]
        assert "icon-allow-overlap" not in group["layout"]
        assert group["layout"]["icon-size"][3] == 14

        detail = by_id["transport-stops-icons-detail"]
        assert detail["minzoom"] == 17
        # platform detail only — the parent station would sit
        # redundantly mid-road between its platforms (the reported
        # "3 icons for 2 bus stops")
        assert detail["filter"] == ["==", ["get", "location_type"], 0]
        # platforms legitimately cluster millimetres apart — overlap OK
        assert detail["layout"]["icon-allow-overlap"] is True
        assert detail["layout"]["icon-size"][3] == 17  # ramp continues

    def test_icon_image_case_chain_uses_literal_names(self) -> None:
        """Per-mode whole literal sprite names (concat is not in the
        subset whitelist) in TRANSPORT_MODES priority order, generic
        root silhouette as the fallback."""
        from server.apps.basemaps.seed_lib import (
            TRANSPORT_FALLBACK_COLORS,
            TRANSPORT_ICON_FALLBACK,
            TRANSPORT_ICONS,
            TRANSPORT_MODES,
        )

        icon_expr = TRANSPORT_STYLE_SUBSET["layers"][1]["layout"]["icon-image"]
        assert icon_expr[0] == "case"
        # flat case: seven delimiter-position needles per mode
        conditions = icon_expr[1:-1:2]
        values = icon_expr[2:-1:2]
        assert len(conditions) == len(values) == ROUTE_NEEDLES * len(TRANSPORT_MODES)
        haystack = ["get", "route_types_basic"]
        for i, (slug, basic_type) in enumerate(TRANSPORT_MODES):
            icon = values[ROUTE_NEEDLES * i]
            assert icon == TRANSPORT_ICONS.get(slug, TRANSPORT_ICON_FALLBACK)
            assert conditions[ROUTE_NEEDLES * i] == ["in", f"[{basic_type}]", haystack]
            assert conditions[ROUTE_NEEDLES * i + ROUTE_NEEDLES - 1] == [
                "in",
                f",{basic_type}]",
                haystack,
            ]
        assert icon_expr[-1] == TRANSPORT_ICON_FALLBACK
        # the color chain keeps the full palette mapping — the tint now
        # lives on the icon bands (FULL doc: SDF icon-color paint)
        bands = {l["id"]: l for l in TRANSPORT_STYLE["layers"] if l["type"] == "symbol"}
        color_expr = bands["transport-stops-primitives"]["paint"]["icon-color"]
        # one flat case chain, one ``any`` of the needles per mode (both
        # profiles share the raw needles since 2026-12-24)
        assert color_expr[0] == "case"
        assert color_expr[2:-1:2] == [
            TRANSPORT_FALLBACK_COLORS[slug] for slug, _ in TRANSPORT_MODES
        ]
        assert color_expr[-1] == TRANSPORT_FALLBACK_COLORS["other"]

    def test_full_style_sdf_halo_and_selection_contract(self) -> None:
        """The FULL document carries the hut-style look (owner decision
        2026-11-15): mode-tinted SDF icons with the white halo ladder,
        hover halo recolor, selected plates under both icon bands."""
        from server.apps.basemaps.seed_lib import (
            TRANSPORT_FALLBACK_COLORS,
            TRANSPORT_MODES,
        )

        layers = {layer["id"]: layer for layer in TRANSPORT_STYLE["layers"]}

        # mode tint on both icon bands — the SAME case chain the
        # circles use (map and legend cannot drift apart)
        mode_colors = [TRANSPORT_FALLBACK_COLORS[s] for s, _ in TRANSPORT_MODES]
        for icon_id in ("transport-stops-icons", "transport-stops-icons-detail"):
            paint = layers[icon_id]["paint"]
            assert paint["icon-color"][0] == "case"
            assert paint["icon-color"][2:-1:2] == mode_colors
            assert paint["icon-color"][-1] == TRANSPORT_FALLBACK_COLORS["other"]
            # the halo is white in every state — hover is the plate below
            # the icon (owner 2026-12-24)
            assert paint["icon-halo-color"] == "#ffffff"
            # crisp outline, zoom-scaled width ladder
            assert paint["icon-halo-blur"] == 0
            assert paint["icon-halo-width"][0] == "interpolate"

        # selected plates under BOTH bands — white plate + ring,
        # everything opacity-gated on feature-state selected (the
        # blue-ring-storm lesson: stroke opacity gates separately)
        for plate_id, minzoom in (
            ("transport-stops-selected", 14),
            ("transport-stops-selected-detail", 17),
        ):
            plate = layers[plate_id]
            assert plate["type"] == "circle"
            assert plate["minzoom"] == minzoom
            assert plate["paint"]["circle-color"] == "#ffffff"
            for key in ("circle-opacity", "circle-stroke-opacity"):
                assert plate["paint"][key] == [
                    "case",
                    ["boolean", ["feature-state", "selected"], False],
                    1,
                    0,
                ]
            # FIXED ring accent — never the mode color, so active
            # cannot read as a bigger hover (owner 2026-11-16)
            assert plate["paint"]["circle-stroke-color"] == "#2673bf"

        # z-order: each plate sits BEFORE its icon band
        order = [layer["id"] for layer in TRANSPORT_STYLE["layers"]]
        assert order.index("transport-stops-selected") < order.index(
            "transport-stops-icons"
        )
        assert order.index("transport-stops-selected-detail") < order.index(
            "transport-stops-icons-detail"
        )

        # feature-state needs a stable per-feature id — the full source
        # promotes the Transitland stable key (the #452 lesson); the
        # subset twin must NOT carry it (subset-forbidden)
        assert (
            TRANSPORT_STYLE["sources"]["transitland_stops"]["promoteId"] == "onestop_id"
        )
        assert "promoteId" not in TRANSPORT_STYLE_SUBSET["sources"]["transitland_stops"]

    def test_route_type_expressions_behavior_unchanged(self) -> None:
        """The flat-case/let refactor of _route_type_present must be
        behavior-identical to the old nested-case form.

        A minimal evaluator for the handful of operators both shapes
        use (case/in/get/let/var/concat/slice/to-string) runs BOTH the
        old expression (reconstructed inline) and the new FULL and
        SUBSET chains against every edge-case haystack — including the
        metro(1)/trolleybus(11)/monorail(12) false-match traps.
        """
        import re

        op_shape = re.compile(r"^[a-z][a-z0-9-]*$")
        empty_env: dict[str, object] = {}

        def ev(
            expr: object, feature: dict[str, object], env: dict[str, object]
        ) -> object:
            if not isinstance(expr, list) or not expr:
                return expr
            if not isinstance(expr[0], str) or not op_shape.match(expr[0]):
                return expr
            op, args = expr[0], expr[1:]
            if op == "get":
                return feature.get(args[0])
            if op == "var":
                return env[args[0]]
            if op == "let":
                bound: dict[str, object] = {
                    **env,
                    args[0]: ev(args[1], feature, env),
                }
                return ev(args[2], feature, bound)
            if op == "case":
                # args has the "case" head stripped: conditions sit at
                # EVEN indices, values at odd — indexing from 1 would
                # test VALUES as conditions
                for i in range(0, len(args) - 1, 2):
                    if ev(args[i], feature, env):
                        return ev(args[i + 1], feature, env)
                return ev(args[-1], feature, env)
            if op == "any":
                return any(ev(arg, feature, env) for arg in args)
            if op == "in":
                needle = ev(args[0], feature, env)
                hay = ev(args[1], feature, env)
                if not isinstance(hay, str):
                    return False  # MapLibre: in with null haystack → false
                return str(needle) in hay
            if op == "concat":
                return "".join(
                    "" if ev(a, feature, env) is None else str(ev(a, feature, env))
                    for a in args
                )
            if op == "slice":
                s = ev(args[0], feature, env)
                return (s if isinstance(s, str) else "")[args[1] : args[2]]
            if op == "to-string":
                v = ev(args[0], feature, env)
                if v is None:
                    return "null"  # JS String(null)
                return str(v).lower() if isinstance(v, bool) else str(v)
            raise AssertionError(f"unexpected operator {op}")

        def old_present(code: int) -> list[object]:  # the pre-refactor form
            hay = ["get", "route_types_basic"]
            return [
                "case",
                ["in", f"[{code}]", hay],
                True,
                ["in", f"[{code}, ", hay],
                True,
                ["in", f", {code}, ", hay],
                True,
                ["in", f", {code}]", hay],
                True,
                False,
            ]

        from server.apps.basemaps.seed_lib import (
            TRANSPORT_MODES,
            _route_type_case,
        )

        full = _route_type_case(
            {slug: slug for slug, _ in TRANSPORT_MODES}, "other", subset=False
        )
        subset = _route_type_case(
            {slug: slug for slug, _ in TRANSPORT_MODES}, "other", subset=True
        )

        haystacks = [
            "[1]",
            "[11]",
            "[12]",
            "[0, 1, 12]",
            "[3, 11]",
            "[2, 3]",
            "[2]",
            "[]",
            "[0, 2, 11]",
            "[7, 11]",
            "[12, 2]",
        ]
        # both serializations of the property: the MVT form above and the
        # MLT form Martin's conversion hands the client (no spaces)
        mlt = [item.replace(", ", ",") for item in haystacks]
        for raw in haystacks + mlt + [None]:
            feature: dict[str, object] = (
                {} if raw is None else {"route_types_basic": raw}
            )
            # old chain: first mode whose old_present() holds (on the MVT form)
            reference: dict[str, object] = (
                {}
                if raw is None
                else {"route_types_basic": raw.replace(", ", ",").replace(",", ", ")}
            )
            expected = "other"
            for slug, code in TRANSPORT_MODES:
                if ev(old_present(code), reference, empty_env):
                    expected = slug
                    break
            assert ev(full, feature, empty_env) == expected, (
                raw,
                "full",
                expected,
            )
            assert ev(subset, feature, empty_env) == expected, (
                raw,
                "subset",
                expected,
            )
        # the delimiter traps: 1 must NOT match 11/12 contexts;
        # monorail(12) outranks trolleybus(11) in TRANSPORT_MODES
        trap: dict[str, object] = {"route_types_basic": "[11, 12]"}
        assert ev(full, trap, empty_env) == "monorail"
        assert ev(subset, trap, empty_env) == "monorail"
        assert ev(full, {"route_types_basic": "[11]"}, empty_env) == "trolleybus"
        assert ev(subset, {"route_types_basic": "[1]"}, empty_env) == "metro"

    def test_no_clustering_anywhere(self) -> None:
        for source in TRANSPORT_STYLE["sources"].values():
            for key in (
                "cluster",
                "clusterMaxZoom",
                "clusterRadius",
                "clusterProperties",
            ):
                assert key not in source, key
        assert all("cluster" not in layer["id"] for layer in TRANSPORT_STYLE["layers"])

    def test_db_colors_overlay_the_fallback_palette(self) -> None:
        """map_seed bakes the live transport category rows' colors into
        the paint (legend parity) — transport_style(colors=...) overrides."""
        from server.apps.basemaps.seed_lib import transport_style

        styled = transport_style({"rail": "#ff0000"})
        bands = {l["id"]: l for l in styled["layers"] if l["type"] == "symbol"}
        color_expr = bands["transport-stops-primitives"]["paint"]["icon-color"]
        assert color_expr[0] == "case"
        assert color_expr[2] == "#ff0000"  # rail (first mode) overridden
        assert color_expr[4] != "#ff0000"  # tram keeps the fallback

    def test_hover_is_a_neutral_plate_never_a_halo(self) -> None:
        """Owner 2026-12-24: "don't use the same color for the halo as the
        icon — this makes it 'fat'". Every transport icon band's halo is
        white in every state; hover shows the white plate + the NEUTRAL
        ring on a layer of its own below the icons (the selection plate
        is raised above them), selected beats hovered (owner 2026-12-18),
        and a palette override reaches ``icon-color`` only."""
        from server.apps.basemaps.seed_lib import transport_style

        for document in (TRANSPORT_STYLE, transport_style({"rail": "#ff0000"})):
            symbols = [
                layer
                for layer in document["layers"]
                if layer["type"] == "symbol" and not layer["id"].endswith("-icon")
            ]
            assert len(symbols) == 5
            for band in symbols:
                assert band["paint"]["icon-halo-color"] == "#ffffff", band["id"]
            ids = [layer["id"] for layer in document["layers"]]
            for hover_id, icon_id in (
                ("transport-stops-hover", "transport-stops-icons"),
                ("transport-stops-hover-detail", "transport-stops-icons-detail"),
            ):
                hover = next(l for l in document["layers"] if l["id"] == hover_id)
                assert ids.index(hover_id) < ids.index(icon_id)
                paint = hover["paint"]
                assert paint["circle-stroke-color"] == "#2d3748"
                assert paint["circle-stroke-color"] != "#2673bf"  # not selected's
                for key in ("circle-opacity", "circle-stroke-opacity"):
                    opacity = eval_paint(paint[key], {})
                    assert opacity(selected=False, hovered=True) == 1
                    assert opacity(selected=True, hovered=True) == 0
                    assert opacity(selected=False, hovered=False) == 0
        styled = transport_style({"rail": "#ff0000"})
        band = next(
            layer
            for layer in styled["layers"]
            if layer["id"] == "transport-stops-icons"
        )
        rail = {"route_types_basic": "[2]"}
        assert eval_paint(band["paint"]["icon-color"], rail)() == "#ff0000"

    def test_style_passes_walker(self) -> None:
        """The subset twin is walker-clean — the whitelist admits
        the vector source keys, the match filter, the case/in/get
        presence paints and the symbol layer's literal icon chain
        (the FULL document legitimately fails: halo paints and
        feature-state are subset-forbidden)."""
        validate_subset_style(TRANSPORT_STYLE_SUBSET)


class HutsIconLadderContractTests(SimpleTestCase):
    """The wd-huts icon ladder must reference SDF sprites only.

    Regression: the far-zoom branch pulled icons from the regular
    ``wd`` primitive sprite. Those SVGs are authored with
    fill="currentColor", which the sprite rasterizer resolves to
    black — and non-SDF icons ignore ``icon-color`` paint anyway — so
    every hut rendered as an untintable black shape below z9. Both
    step branches must stay on ``wd-sdf:`` names so the type color +
    white halo paint applies at every zoom.
    """

    @staticmethod
    def _icon_name_literals(node: Any) -> set[str]:
        """Collect icon-name literals (sprite refs and concat prefixes)."""
        if isinstance(node, str):
            return {node} if ("/" in node or ":" in node) else set()
        if isinstance(node, list):
            names: set[str] = set()
            for child in node:
                names |= HutsIconLadderContractTests._icon_name_literals(child)
            return names
        return set()

    def test_icon_ladder_is_sdf_only(self) -> None:
        """One glyph at every zoom: the mono shape through the SDF sprite,
        tinted with the per-type color — no primitive band (owner decision
        2026-12-07)."""
        layer = next(
            layer for layer in HUTS_STYLE["layers"] if layer["id"] == "wd-huts"
        )
        expr = layer["layout"]["icon-image"]
        assert expr[0] == "coalesce"
        assert self._icon_name_literals(expr) == {
            "wd-sdf:mono/amenity.",
            "wd-sdf:mono/amenity.accommodation.unknown",
        }
        assert all(
            name.startswith("wd-sdf:") for name in self._icon_name_literals(expr)
        )

    def test_halo_paint_present(self) -> None:
        """The white border (halo) paint both zoom branches rely on.

        icon-halo-width is absolute pixels (not scaled by icon-size),
        so it must follow the icon-size ladder: a proportionally thin
        border at every zoom around the scaled-down glyphs (2026-12-07).
        """
        layer = next(
            layer for layer in HUTS_STYLE["layers"] if layer["id"] == "wd-huts"
        )
        paint = layer["paint"]
        assert paint["icon-halo-color"] == "#ffffff"
        # tracks the icon-size ladder (0.12 → 0.56): thin far out, 1.2px
        # from z16
        ladder = paint["icon-halo-width"]
        assert ladder[0] == "interpolate"
        stops = dict(zip(ladder[3::2], ladder[4::2]))
        assert stops == {7: 0.35, 9: 0.5, 11: 0.7, 13: 0.9, 16: 1.2, 20: 1.5}
        # crisp border, no glow
        assert paint["icon-halo-blur"] == 0
        # runtime tint source: per-type color from the tiles
        assert paint["icon-color"][0] == "coalesce"


class ClusteringConfigTests(SimpleTestCase):
    def test_seed_schema_passes(self) -> None:
        validate_clustering_config(CLUSTERING_CONFIG)

    def test_literal_fallbacks_pass(self) -> None:
        validate_clustering_config(
            {"enabled": True, "source": "wd-huts", "bubble": {"color": "#346751"}}
        )

    def test_unknown_key_rejected(self) -> None:
        with pytest.raises(StyleValidationError, match="maxzoom"):
            validate_clustering_config({**CLUSTERING_CONFIG, "maxzoom": 11})

    def test_bad_types_rejected(self) -> None:
        with pytest.raises(StyleValidationError, match="enabled"):
            validate_clustering_config({**CLUSTERING_CONFIG, "enabled": "yes"})
        with pytest.raises(StyleValidationError, match="radius"):
            validate_clustering_config({**CLUSTERING_CONFIG, "radius": "big"})
        with pytest.raises(StyleValidationError, match="bubble.colorProperty"):
            validate_clustering_config(
                {**CLUSTERING_CONFIG, "bubble": {"colorProperty": 3}}
            )

    def test_non_object_rejected(self) -> None:
        with pytest.raises(StyleValidationError):
            validate_clustering_config(["enabled"])


# ── pick_variant (unsaved rows — no DB) ───────────────────────────────


def _row(spec: str, profile: str, order: int = 0) -> MapLayer:
    layer = MapLayer(slug="x", spec=spec, profile=profile, order=order)
    return layer


class PickVariantWalk(SimpleTestCase):
    def test_omitted_profile_prefers_full_at_tier(self) -> None:
        subset_medium = _row("medium", "subset")
        full_medium = _row("medium", "full")
        picked = MapLayer.pick_variant([subset_medium, full_medium], "medium")
        assert picked is full_medium

    def test_full_respects_tier_before_richness(self) -> None:
        subset_high = _row("high", "subset")
        full_medium = _row("medium", "full")
        picked = MapLayer.pick_variant([full_medium, subset_high], "high", "full")
        assert picked is subset_high

    def test_full_prefers_full_within_tier(self) -> None:
        subset_medium = _row("medium", "subset")
        full_medium = _row("medium", "full")
        picked = MapLayer.pick_variant([subset_medium, full_medium], "medium", "full")
        assert picked is full_medium

    def test_full_falls_back_through_chain(self) -> None:
        full_low = _row("low", "full")
        subset_medium = _row("medium", "subset")
        # high wanted: chain is (high, medium, low) — medium beats low.
        picked = MapLayer.pick_variant([full_low, subset_medium], "high", "full")
        assert picked is subset_medium

    def test_subset_never_receives_full(self) -> None:
        full_medium = _row("medium", "full")
        assert MapLayer.pick_variant([full_medium], "medium", "subset") is None

    def test_subset_walks_tiers(self) -> None:
        subset_low = _row("low", "subset")
        full_medium = _row("medium", "full")
        picked = MapLayer.pick_variant([full_medium, subset_low], "high", "subset")
        assert picked is subset_low

    def test_no_spec_returns_first_row(self) -> None:
        subset = _row("medium", "subset")
        full = _row("high", "full")
        assert MapLayer.pick_variant([full, subset], None) is full


# ── Model contract (DB) ───────────────────────────────────────────────


def _make(
    slug: str,
    spec: str = "medium",
    profile: str = "full",
    style: dict[str, Any] | None = None,
    version: str | None = None,
) -> MapLayer:
    return MapLayer.objects.create(
        slug=slug,
        spec=spec,
        profile=profile,
        style=style if style is not None else deepcopy(SUBSET_RASTER),
        version=version
        if version is not None
        else (SUBSET_REVISION if profile == "subset" else STYLE_SPEC_VERSION),
    )


def _unsaved(
    slug: str,
    spec: str = "medium",
    profile: str = "full",
    style: dict[str, Any] | None = None,
) -> MapLayer:
    """An UNSAVED instance for ``clean()``-path tests — the attribution
    requirement only fires on saved rows (``self.pk`` gate), so clean()
    tests avoid it by never touching the DB."""
    return MapLayer(
        slug=slug,
        spec=spec,
        profile=profile,
        style=style if style is not None else deepcopy(SUBSET_RASTER),
        version=SUBSET_REVISION if profile == "subset" else STYLE_SPEC_VERSION,
    )


@pytest.mark.django_db
class TestModelContract:
    def test_unique_slug_spec_profile(self) -> None:
        _make("dup", "medium", "full")
        with pytest.raises(IntegrityError):
            MapLayer.objects.create(
                slug="dup",
                spec="medium",
                profile="full",
                style=deepcopy(SUBSET_RASTER),
                version="1.0",
            )

    def test_same_slug_spec_two_profiles_allowed(self) -> None:
        _make("pair", "medium", "full", style=deepcopy(FULL_CIRCLE))
        _make("pair", "medium", "subset")
        assert MapLayer.objects.filter(slug="pair").count() == 2

    def test_invalid_profile_rejected(self) -> None:
        with pytest.raises(IntegrityError):
            MapLayer.objects.create(
                slug="bad",
                spec="medium",
                profile="leaflet",
                style=deepcopy(SUBSET_RASTER),
            )

    def test_clean_requires_version_for_inline(self) -> None:
        layer = _make("v", version="")
        layer.version = ""
        with pytest.raises(ValidationError) as excinfo:
            layer.clean()
        assert "version" in excinfo.value.message_dict

    def test_clean_allows_empty_version_for_style_url(self) -> None:
        layer = MapLayer(
            slug="ext", spec="medium", style_url="https://example.org/s.json"
        )
        layer.clean()  # no version required

    def test_clean_validates_version_shape(self) -> None:
        layer = _make("vshape")
        layer.version = "not-a-version"
        with pytest.raises(ValidationError) as excinfo:
            layer.clean()
        assert "version" in excinfo.value.message_dict

    def test_clean_runs_subset_walker(self) -> None:
        layer = _make("s", profile="subset", style=FILL_STYLE)
        with pytest.raises(ValidationError) as excinfo:
            layer.clean()
        assert "style" in excinfo.value.message_dict

    def test_clean_accepts_valid_subset(self) -> None:
        style = deepcopy(SUBSET_RASTER)
        style["layers"][0]["paint"] = {"raster-opacity": 0.8}  # token-free
        layer = _unsaved("sok", profile="subset", style=style)
        layer.clean()

    def test_clean_validates_clustering_config(self) -> None:
        layer = _make("cl")
        layer.config = {"clustering": {**CLUSTERING_CONFIG, "bogus": 1}}
        with pytest.raises(ValidationError) as excinfo:
            layer.clean()
        assert "config" in excinfo.value.message_dict


# ── Seed tagging + REAL gating ────────────────────────────────────────


@pytest.mark.django_db
class TestSeedTagging:
    def test_one_time_tagging(self) -> None:
        call_command("map_seed", verbosity=0)
        mtb = MapLayer.objects.get(slug="mtb", spec="medium")
        assert mtb.profile == "subset"
        assert mtb.version == SUBSET_REVISION
        world_topo = MapLayer.objects.get(slug="world-topo", spec="high")
        assert world_topo.profile == "subset"
        huts = MapLayer.objects.get(slug="huts", spec="medium", profile="full")
        assert huts.profile == "full"
        assert huts.version == STYLE_SPEC_VERSION
        maptiler = MapLayer.objects.get(slug="maptiler-hybrid", spec="high")
        assert maptiler.profile == "full"
        assert maptiler.version == ""
        # Retagged in place — no orphan full twins beside the subset rows.
        assert not MapLayer.objects.filter(slug="mtb", profile="full").exists()

    def test_transport_stops_single_subset_row_seeded(self) -> None:
        """Owner decision 2026-11-15 (accommodations pattern): the
        overlay seeds a FULL parent — SDF icons, mode tint, halo,
        hover/selection — plus the subset twin (the previous single
        document) for fallback clients."""
        call_command("map_seed", verbosity=0)
        rows = MapLayer.objects.filter(slug="transport-stops")
        assert rows.count() == 2
        full = rows.get(profile="full")
        assert (full.spec, full.profile) == ("medium", "full")
        assert full.min_zoom == 11
        assert full.style is not None
        # the hut-style look: SDF pack, tinted icons, selected plates.
        # The FULL upgrade splices a selected-plate and its icon twin
        # before each icon band, and merges the names into the icon bands
        # (one symbol per stop: a name never outlives its icon, and a
        # colliding name drops instead of the icon — 2026-12-24).
        assert full.style["sprite"][0]["url"].endswith("/sdf_sprite/transport")
        assert [layer["id"] for layer in full.style["layers"]] == [
            "transport-stops-primitives",
            "transport-stops-icons-major",
            "transport-stops-icons-stations",
            "transport-stops-hover",
            "transport-stops-selected",
            "transport-stops-selected-icon",
            "transport-stops-icons",
            "transport-stops-hover-detail",
            "transport-stops-selected-detail",
            "transport-stops-selected-detail-icon",
            "transport-stops-icons-detail",
        ]
        twin = rows.get(profile="subset")
        assert (twin.spec, twin.profile) == ("medium", "subset")
        assert twin.version == SUBSET_REVISION
        assert twin.style is not None
        assert twin.min_zoom == 11
        # primitives z11–z13.99, stations mono a zoom early, then the
        # labels+neighborhood and labels+detail bands (labels BEFORE
        # their icons: the later layer wins cross-layer collision)
        assert [layer["id"] for layer in twin.style["layers"]] == [
            "transport-stops-primitives",
            "transport-stops-icons-stations",
            "transport-stops-labels",
            "transport-stops-icons",
            "transport-stops-labels-detail",
            "transport-stops-icons-detail",
        ]
        assert twin.style["layers"][0]["minzoom"] == 11
        assert twin.style["layers"][0]["maxzoom"] == 14
        assert twin.style["layers"][1]["minzoom"] == 13
        assert twin.style["layers"][1]["maxzoom"] == 14
        # labels from mid-band (z15), icon band from z14
        assert twin.style["layers"][2]["minzoom"] == 15
        assert twin.style["layers"][2]["maxzoom"] == 17
        assert twin.style["layers"][3]["minzoom"] == 14
        assert twin.style["layers"][3]["maxzoom"] == 17
        assert twin.style["layers"][4]["minzoom"] == 17
        assert twin.style["layers"][5]["minzoom"] == 17
        # slug-level config (filter) rides the row
        assert twin.config is not None
        assert "filters" in twin.config

    def test_huts_subset_variant_seeded(self) -> None:
        """Both huts rows at the same tier; the slug-level config (filters
        + clustering) rides both rows — clustering feeds the fallback's
        own marker rendering; the twin drops the day-strip and selection
        layers and strips promoteId from both sources."""
        call_command("map_seed", verbosity=0)
        full = MapLayer.objects.get(slug="huts", spec="medium", profile="full")
        assert full.version == STYLE_SPEC_VERSION
        subset = MapLayer.objects.get(slug="huts", spec="medium", profile="subset")
        assert subset.version == SUBSET_REVISION
        for row in (full, subset):
            assert row.config is not None
            assert "clustering" in row.config
            assert "filters" in row.config
        assert subset.style is not None
        assert set(subset.style["sources"]) == {"wd-huts", "wd-bookings"}
        assert all(
            "promoteId" not in source for source in subset.style["sources"].values()
        )
        assert [layer["id"] for layer in subset.style["layers"]] == [
            "wd-huts-occupation",
            "wd-huts",
        ]
        # Parameter precedence (variant replaces the parent list): the
        # twin drops the inert icon-scale slider — its baked icon-size
        # ladder never reads the token — and keeps {{date}} for the
        # wd-bookings template; the full row keeps both knobs.
        assert set(full.layer_parameters.values_list("parameter__slug", flat=True)) == {
            "huts.icon_scale",
            "date",
        }
        assert set(
            subset.layer_parameters.values_list("parameter__slug", flat=True)
        ) == {"date"}

    def test_seed_idempotent_profiles(self) -> None:
        call_command("map_seed", verbosity=0)
        before = sorted(
            MapLayer.objects.values_list("slug", "spec", "profile", "version")
        )
        call_command("map_seed", verbosity=0)
        after = sorted(
            MapLayer.objects.values_list("slug", "spec", "profile", "version")
        )
        assert before == after

    def test_huts_config_carries_clustering(self) -> None:
        call_command("map_seed", verbosity=0)
        huts = MapLayer.objects.get(slug="huts", spec="medium", profile="full")
        assert huts.config is not None
        assert huts.config["clustering"] == CLUSTERING_CONFIG
        assert "filters" in huts.config

    def test_seed_gate_rejects_non_subset_style(self) -> None:
        """The seed gate raises ``CommandError`` naming the row (the
        walker's message rides along) and writes nothing."""
        command = Command()
        parent = {
            "slug": "bad",
            "role": MapLayer.Role.overlay,
            "name": "Bad",
            "style": FILL_STYLE,
            "profile": MapLayer.Profile.subset,
            "version": SUBSET_REVISION,
        }
        with pytest.raises(CommandError, match=r"bad \[medium/subset\]: "):
            command._seed_layer(parent, parent, {}, {}, {}, MapCoverage())
        assert not MapLayer.objects.filter(slug="bad").exists()

    def test_seed_gate_requires_version_for_inline(self) -> None:
        command = Command()
        parent = {
            "slug": "noversion",
            "role": MapLayer.Role.overlay,
            "name": "NoVersion",
            "style": deepcopy(SUBSET_RASTER),
            "profile": MapLayer.Profile.full,
            "version": "",
        }
        with pytest.raises(CommandError, match="rules version"):
            command._seed_layer(parent, parent, {}, {}, {}, MapCoverage())
        assert not MapLayer.objects.filter(slug="noversion").exists()

    def test_seed_gate_writes_an_inline_row_once(self) -> None:
        """The direct call still plans, gates and writes: the row exists
        afterwards with its rules version and a recorded digest."""
        command = Command()
        parent = {
            "slug": "direct",
            "role": MapLayer.Role.overlay,
            "name": "Direct",
            "style": deepcopy(SUBSET_RASTER),
            "profile": MapLayer.Profile.subset,
            "version": SUBSET_REVISION,
        }
        created, updated = command._seed_layer(
            parent, parent, {}, {}, {}, MapCoverage()
        )
        assert (created, updated) == (1, 0)
        row = MapLayer.objects.get(slug="direct", spec="medium", profile="subset")
        assert row.version == SUBSET_REVISION
        assert row.seed_state() == "seeded"
        created, updated = command._seed_layer(
            parent, parent, {}, {}, {}, MapCoverage()
        )
        assert (created, updated) == (0, 0)  # nothing differed: no write

    def test_seed_gate_needs_the_seed_templates_first(self) -> None:
        """A bound definition cannot be written before its template row
        exists — the command seeds templates first; a direct call
        refuses."""
        from server.apps.basemaps.management.commands.map_seed import LAYERS

        command = Command()
        parent = deepcopy(next(e for e in LAYERS if e["slug"] == "restaurant"))
        (variant,) = parent["variants"]
        with pytest.raises(CommandError, match="does not exist yet"):
            command._seed_layer(parent, parent, {}, {}, {}, MapCoverage())
        with pytest.raises(CommandError, match="does not exist yet"):
            command._seed_layer(variant, parent, {}, {}, {}, MapCoverage())
        assert not MapLayer.objects.filter(slug="restaurant").exists()


@pytest.mark.django_db
class TestSweepCommand:
    def test_sweep_passes_after_seed(self) -> None:
        call_command("map_seed", verbosity=0)
        call_command("validate_map_styles")

    def test_sweep_fails_on_subset_drift(self) -> None:
        call_command("map_seed", verbosity=0)
        drifted = MapLayer.objects.filter(slug="mtb").update(style=FILL_STYLE)
        assert drifted == 1
        with pytest.raises(CommandError):
            call_command("validate_map_styles")

    def test_sweep_fails_on_missing_version(self) -> None:
        call_command("map_seed", verbosity=0)
        MapLayer.objects.filter(slug="cycling").update(version="")
        with pytest.raises(CommandError):
            call_command("validate_map_styles")

    # ── template-bound rows (openspec map-style-templates D9) ─────────

    def _bound_pair(self) -> tuple[Any, MapLayer]:
        """A minimal template and one row bound to it (built with the ORM —
        the seed still writes the POI rows inline in PR A)."""
        from server.apps.basemaps.models import MapStyleTemplate

        template = MapStyleTemplate.objects.create(
            slug="sweep-template",
            profile="full",
            version="26.4.4",
            document={
                "version": 8,
                "sources": {
                    "wd-{{layer.slug}}": {"type": "vector", "tiles": ["https://t/x"]}
                },
                "layers": [
                    {
                        "id": "{{layer.slug}}",
                        "type": "circle",
                        "source": "wd-{{layer.slug}}",
                        "source-layer": "x",
                        "paint": {"circle-radius": "{{layer.radius}}"},
                    }
                ],
            },
            bindings_schema={"radius": {"type": "number", "default": 3}},
        )
        row = MapLayer.objects.create(
            slug="sweep-bound",
            spec="medium",
            profile="full",
            role="overlay",
            min_zoom=5.0,
            style_template=template,
            style_bindings={},
        )
        return template, row

    def _sweep(self) -> tuple[str, str]:
        """Run the sweep; return its stdout and stderr (the CommandError
        propagates after every failure was written)."""
        stdout, stderr = io.StringIO(), io.StringIO()
        call_command("validate_map_styles", stdout=stdout, stderr=stderr)
        return stdout.getvalue(), stderr.getvalue()

    def test_sweep_covers_bound_rows_on_their_effective_document(self) -> None:
        template, row = self._bound_pair()
        stdout, stderr = self._sweep()
        assert stderr == ""
        assert "all 1 style(s) valid (1 template-bound" in stdout

        # a stored binding key the template does not declare (ORM write —
        # ``clean()`` bypassed) fails the sweep naming the layer and the key
        MapLayer.objects.filter(pk=row.pk).update(style_bindings={"bogus": 1})
        _stdout, stderr = self._sweep_failing()
        assert "sweep-bound [medium/full]" in stderr and "bogus" in stderr

        # a required key the row lacks → the bound document cannot be produced
        MapLayer.objects.filter(pk=row.pk).update(style_bindings={})
        type(template).objects.filter(pk=template.pk).update(
            bindings_schema={"radius": {"type": "number"}}
        )
        _stdout, stderr = self._sweep_failing()
        assert "sweep-bound [medium/full]: bound document cannot be produced" in stderr
        assert "radius" in stderr

        # a profile the template does not have
        type(template).objects.filter(pk=template.pk).update(
            bindings_schema={"radius": {"type": "number", "default": 3}}
        )
        MapLayer.objects.filter(pk=row.pk).update(style_bindings={}, profile="subset")
        _stdout, stderr = self._sweep_failing()
        assert "sweep-bound [medium/subset]: profile mismatch" in stderr

        # the template's rules version is the bound documents'
        MapLayer.objects.filter(pk=row.pk).update(profile="full")
        type(template).objects.filter(pk=template.pk).update(version="")
        _stdout, stderr = self._sweep_failing()
        assert (
            "sweep-bound [medium/full]: bound rows take their rules version" in stderr
        )

    def _sweep_failing(self) -> tuple[str, str]:
        """Run the sweep expecting it to fail; return its stdout and stderr."""
        stdout, stderr = io.StringIO(), io.StringIO()
        with pytest.raises(CommandError):
            call_command("validate_map_styles", stdout=stdout, stderr=stderr)
        return stdout.getvalue(), stderr.getvalue()

    def test_sweep_takes_the_styl_ignore_list_from_the_template(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from server.apps.basemaps.management.commands import (
            validate_map_styles as sweep,
        )

        def fake_styl(_style: dict[str, Any], ignored_rules: Any = None) -> Any:
            ignored = set(ignored_rules or ())
            errors = [] if "E003" in ignored else ["E003 sources.x: missing tiles"]
            return validation.StylResult(errors, [])

        monkeypatch.setattr(sweep, "run_styl", fake_styl)
        template, row = self._bound_pair()
        type(template).objects.filter(pk=template.pk).update(
            styl_ignored_rules=["E003"]
        )
        inline = _make("inline-ignored", style=deepcopy(SUBSET_RASTER), version="1.0")
        # the sweep checks parameter tokens against the row's links too (as
        # ``MapLayer.clean()`` does — review round 3, nit 6): the test
        # style's ``{{test.opacity}}`` must be a linked parameter
        from server.apps.basemaps.models import MapLayerParameter, MapParameter

        parameter = MapParameter.objects.create(
            slug="test.opacity",
            kind=MapParameter.Kind.number,
            label="Opacity",
            description="",
            default=1,
            constraints=None,
        )
        MapLayerParameter.objects.create(layer=inline, parameter=parameter)
        MapLayer.objects.filter(slug="inline-ignored").update(
            styl_ignored_rules=["E003"]
        )
        stdout, stderr = self._sweep()
        assert stderr == "" and "styl ran on 2" in stdout
        # without the template's ignore list the bound document fails
        type(template).objects.filter(pk=template.pk).update(styl_ignored_rules=None)
        _stdout, stderr = self._sweep_failing()
        assert "sweep-bound [medium/full]: styl: E003" in stderr
        assert "inline-ignored" not in stderr

    def test_sweep_fails_on_an_inline_binding_token_and_on_unlinked_parameters(
        self,
    ) -> None:
        """Review round 3, nit 6: the sweep also runs the two document
        checks ``MapLayer.clean()`` makes and an ORM write skips — no
        binding token in a stored inline style, and every parameter token
        the document references linked on the row (inline and bound
        alike)."""
        from server.apps.basemaps.models import MapLayerParameter, MapParameter

        template, row = self._bound_pair()
        smuggled: dict[str, Any] = {
            "version": 8,
            "name": "smuggled",
            "sources": {"wd-x": {"type": "vector", "tiles": ["https://t/x"]}},
            "layers": [
                {
                    "id": "x",
                    "type": "circle",
                    "source": "wd-x",
                    "source-layer": "x",
                    "paint": {"circle-radius": "{{layer.radius}}"},
                }
            ],
        }
        inline = _make("inline-smuggled", style=smuggled)
        _stdout, stderr = self._sweep_failing()
        assert (
            "inline-smuggled [medium/full]: leftover binding token(s) in the "
            "inline style: {{layer.radius}}"
        ) in stderr
        assert "sweep-bound" not in stderr  # the bound row is fine

        # the token replaced by a parameter the row does not link — an
        # inert knob on the inline row …
        parameter = MapParameter.objects.create(
            slug="sweep.knob",
            kind=MapParameter.Kind.number,
            label="Knob",
            description="",
            default=1,
            constraints=None,
        )
        smuggled["layers"][0]["paint"]["circle-radius"] = ["*", 3, "{{sweep.knob}}"]
        MapLayer.objects.filter(pk=inline.pk).update(style=smuggled)
        _stdout, stderr = self._sweep_failing()
        assert (
            "inline-smuggled [medium/full]: unlinked parameter token(s) — the row "
            "does not link a parameter its document references: {{sweep.knob}}"
        ) in stderr
        # … and on the BOUND row: its template gained the token
        document = deepcopy(template.document)
        document["layers"][0]["paint"]["circle-opacity"] = ["*", 1, "{{sweep.knob}}"]
        type(template).objects.filter(pk=template.pk).update(document=document)
        cache.clear()
        _stdout, stderr = self._sweep_failing()
        assert "sweep-bound [medium/full]: unlinked parameter token(s)" in stderr
        assert "{{sweep.knob}}" in stderr
        # linking the parameter on both rows clears both
        for target in (inline, row):
            MapLayerParameter.objects.create(layer=target, parameter=parameter)
        stdout, stderr = self._sweep()
        assert stderr == ""
        assert "all 2 style(s) valid (1 template-bound" in stdout

    def test_export_fixtures_exports_the_effective_document(
        self, tmp_path: Any
    ) -> None:
        """A template-bound basemap exports the document a client fetches —
        the template bound to the row's values; a row that cannot bind is
        reported and skipped."""
        template, row = self._bound_pair()
        basemap = MapLayer.objects.create(
            slug="sweep-base",
            spec="high",
            profile="full",
            role="basemap",
            style_template=template,
            style_bindings={},
        )
        call_command("map_export_fixtures", out=str(tmp_path), stdout=io.StringIO())
        written = json.loads((tmp_path / "sweep-base.json").read_text())
        effective = basemap.effective_style()
        assert effective is not None and written == effective
        assert written["layers"][0]["id"] == "sweep-base"  # bound, not the template
        assert "{{layer." not in json.dumps(written)
        assert not (tmp_path / "sweep-bound.json").exists()  # overlays are not exported

        type(template).objects.filter(pk=template.pk).update(
            bindings_schema={"radius": {"type": "number"}}
        )
        (tmp_path / "sweep-base.json").unlink()
        stdout = io.StringIO()
        call_command("map_export_fixtures", out=str(tmp_path), stdout=stdout)
        assert not (tmp_path / "sweep-base.json").exists()
        assert "skipped sweep-base" in stdout.getvalue()
        assert "radius" in stdout.getvalue()


@pytest.mark.django_db
class TestDumpCommand:
    """dump_map_styles CI-input behavior: written files (FULL and
    SUBSET profiles — both validators see every document since the
    2026-11-06 staging incident), parameter-token resolution, and the
    _skipped.txt manifest for styl-ignored rows."""

    def test_dump_writes_all_profiles_and_ignored_manifest(self, tmp_path: Any) -> None:
        call_command(DumpCommand(), out=str(tmp_path))
        names = sorted(path.name for path in tmp_path.iterdir())
        # Authored full styles without an ignore list are dumped …
        assert "huts--medium--full.json" in names
        # … and so are the subset twins (walker-owned AND validator-
        # owned now: styl + the maplibre validator run over every dump)
        assert "huts--medium--subset.json" in names
        assert "world-topo--high--subset.json" in names
        assert "mtb--medium--subset.json" in names
        assert "transport-stops--medium--subset.json" in names
        assert "restaurant--medium--subset.json" in names
        body = json.loads((tmp_path / "huts--medium--full.json").read_text())
        assert body["version"] == 8
        # styl-ignored (["*"]) rows are STILL WRITTEN + manifested:
        # the styl job skips them via _skipped.txt, but the MapLibre
        # validator needs the real (composed) documents — the basemap
        # blocks only exist in the dump since the serve-time
        # composition landed (owner 2026-11-17).
        assert "world-satellite-hybrid--high--full.json" in names
        assert (
            "wd-outdoor-base-ofm-hill--high--full.json" in names
        )  # styl-skipped basemap, written + composed
        ofm = json.loads(
            (tmp_path / "wd-outdoor-base-ofm-hill--high--full.json").read_text()
        )
        assert any(
            layer["id"].startswith("wd-basemap-transit-") for layer in ofm["layers"]
        )
        manifest = (tmp_path / "_skipped.txt").read_text().split()
        assert "world-satellite-hybrid" in manifest
        assert "ch-swisstopo-light" in manifest  # variant-level ["*"]
        assert "ch-swisstopo-full" in manifest
        assert "wd-outdoor-base-ofm-hill" in manifest
        assert "huts" not in manifest

    def test_dump_resolves_parameter_tokens(self, tmp_path: Any) -> None:
        """The dump is the RESOLVED form (frontend validation parity):
        scalar tokens baked to their defaults, opacity-curve tokens to
        their default EXPRESSIONS — styl rejects unresolved token
        strings (E018) and the maplibre validator rejects strings in
        numeric expression slots. ``{{env:…}}``/``{{date}}`` tokens
        embedded in URL strings legitimately stay."""
        call_command(DumpCommand(), out=str(tmp_path))
        huts = (tmp_path / "huts--medium--full.json").read_text()
        assert "{{huts.icon_scale}}" not in huts
        cycling = json.loads((tmp_path / "cycling--medium--subset.json").read_text())
        # the resolved opacity default is an interpolate EXPRESSION
        opacity = cycling["layers"][0]["paint"]["raster-opacity"]
        assert isinstance(opacity, list)
        assert opacity[0] == "interpolate"
        accommodations = (tmp_path / "accommodations--medium--full.json").read_text()
        assert "{{accommodations.icon_scale}}" not in accommodations
        # env/URL-embedded tokens are serve-time, not dump-time
        assert "{{env:MARTIN_TILE_URL}}" in accommodations


# ── API surface ───────────────────────────────────────────────────────


@pytest.mark.django_db
class TestApiProfile:
    @pytest.fixture(autouse=True)
    def _clear_catalog_memos(self) -> Generator[None, None, None]:
        """Catalog memos and rendered bodies outlive the DB transaction —
        a prior test's cached body (keyed by an ETag folding the same
        memoized version + query string) can leak into this test's
        response and break exact-list assertions. Clear the memos around
        every test so each computes fresh keys (the same pattern as
        test_style_cache_epoch's ``_clean_epoch``)."""
        cache.delete(CATALOG_VERSION_CACHE_KEY)
        cache.delete(STYLE_BODIES_EPOCH_KEY)
        yield
        cache.delete(CATALOG_VERSION_CACHE_KEY)
        cache.delete(STYLE_BODIES_EPOCH_KEY)

    def _seed_variants(self) -> None:
        """Same-tier pair (medium full+subset) + a full-only slug — the
        omitted-profile resolution picks the first row by (role, order,
        slug, spec, profile): medium/full, full preferred within the
        tier."""
        _make("hybrid", "medium", "full", style=deepcopy(FULL_CIRCLE))
        _make("hybrid", "medium", "subset")
        _make("onlyfull", "medium", "full", style=deepcopy(FULL_CIRCLE))

    def _seed_tier_variants(self) -> None:
        """Cross-tier pair for the tier-before-richness walk."""
        _make("hybrid", "high", "subset")
        _make("hybrid", "medium", "full", style=deepcopy(FULL_CIRCLE))

    def test_seeded_subset_catalog_includes_transport_stops(self) -> None:
        """Owner report: 'public transport does not work' on the Leaflet
        fallback — the subset twin makes the overlay subset-servable at
        the same tier, and unprofiled clients keep the full row."""
        call_command("map_seed", verbosity=0)
        response = Client().get("/v1/map/layers?profile=subset")
        assert response.status_code == 200
        entries = {entry["slug"]: entry for entry in response.json()["data"]}
        assert "transport-stops" in entries
        entry = entries["transport-stops"]
        assert entry["profile"] == "subset"
        assert entry["version"] == SUBSET_REVISION
        assert "profile=subset" in entry["style_url"]
        # The style endpoint serves the subset document (no promoteId).
        style = Client().get("/v1/map/styles/transport-stops.json?profile=subset")
        assert style.status_code == 200
        assert "promoteId" not in style.json()["sources"]["transitland_stops"]
        assert "transport-stops-icons" in [
            layer["id"] for layer in style.json()["layers"]
        ]
        # Unprofiled requests resolve the FULL parent (the hut-style
        # document); fallback clients ask profile=subset explicitly.
        unprofiled = Client().get("/v1/map/layers/transport-stops")
        assert unprofiled.json()["profile"] == "full"
        assert unprofiled.json()["style_url"].endswith("/sdf_sprite/transport") is (
            False
        )  # sprite lives in the style document, not the URL

    def test_seeded_subset_catalog_includes_huts(self) -> None:
        """Owner decision: the huts overlay appears in the subset catalog
        and becomes menu-toggleable on the Leaflet fallback — the twin
        carries BOTH sources (the fallback reads wd-bookings for
        availability); unprofiled clients keep the full row."""
        call_command("map_seed", verbosity=0)
        response = Client().get("/v1/map/layers?profile=subset")
        assert response.status_code == 200
        entries = {entry["slug"]: entry for entry in response.json()["data"]}
        assert "huts" in entries
        entry = entries["huts"]
        assert entry["profile"] == "subset"
        assert entry["version"] == SUBSET_REVISION
        assert "profile=subset" in entry["style_url"]
        style = Client().get("/v1/map/styles/huts.json?profile=subset")
        assert style.status_code == 200
        body = style.json()
        assert [layer["id"] for layer in body["layers"]] == [
            "wd-huts-occupation",
            "wd-huts",
        ]
        assert set(body["sources"]) == {"wd-huts", "wd-bookings"}
        unprofiled = Client().get("/v1/map/layers/huts")
        assert unprofiled.json()["profile"] == "full"

    def _entry(self, client: Client, slug: str, query: str = "") -> dict[str, Any]:
        response = client.get(f"/v1/map/layers/{slug}{query}")
        assert response.status_code == 200, response.content
        return response.json()

    def test_omitted_profile_is_byte_compatible(self) -> None:
        self._seed_variants()
        entry = self._entry(Client(), "hybrid")
        assert entry["profile"] == "full"  # full preferred when both exist
        assert entry["version"] == STYLE_SPEC_VERSION
        assert "profile=" not in entry["style_url"]  # #331 byte-compat
        assert "spec=medium" in entry["style_url"]

    def test_profile_subset_resolves_subset_row(self) -> None:
        self._seed_variants()
        entry = self._entry(Client(), "hybrid", "?profile=subset")
        assert entry["profile"] == "subset"
        assert entry["version"] == SUBSET_REVISION
        assert "profile=subset" in entry["style_url"]

    def test_tier_respected_before_richness(self) -> None:
        self._seed_tier_variants()
        entry = self._entry(Client(), "hybrid", "?spec=high&profile=full")
        assert entry["spec"] == "high"
        assert entry["profile"] == "subset"  # subset@high beats full@medium

    def test_full_only_slug_absent_for_subset_clients(self) -> None:
        self._seed_variants()
        client = Client()
        listed = client.get("/v1/map/layers?profile=subset").json()["data"]
        assert [entry["slug"] for entry in listed] == ["hybrid"]
        assert client.get("/v1/map/layers/onlyfull?profile=subset").status_code == 404
        assert (
            client.get("/v1/map/styles/onlyfull.json?profile=subset").status_code == 404
        )

    def test_style_endpoint_serves_subset_row(self) -> None:
        self._seed_variants()
        response = Client().get("/v1/map/styles/hybrid.json?profile=subset")
        assert response.status_code == 200
        body = response.json()
        assert body["sources"]["wd-test"]["type"] == "raster"

    def test_etag_differs_per_profile(self) -> None:
        self._seed_variants()
        client = Client()
        unprofiled = client.get("/v1/map/layers").headers["ETag"]
        subset = client.get("/v1/map/layers?profile=subset").headers["ETag"]
        full = client.get("/v1/map/layers?profile=full").headers["ETag"]
        assert unprofiled != subset
        assert unprofiled != full
        assert subset != full


class StyleEndpointUrlTests(SimpleTestCase):
    def test_no_profile_param_when_omitted(self) -> None:
        assert style_endpoint_url("x", "medium") == "/v1/map/styles/x.json?spec=medium"

    def test_profile_param_appended_when_given(self) -> None:
        assert (
            style_endpoint_url("x", "medium", "subset")
            == "/v1/map/styles/x.json?spec=medium&profile=subset"
        )
        assert (
            style_endpoint_url("x", None, "subset")
            == "/v1/map/styles/x.json?profile=subset"
        )


# ── styl save-time integration (mocked subprocess — no binary needed) ─

#: Realistic styl diagnostics (first lines; ``-->``/``hint:`` dropped).
_STYL_E003 = (
    "error[E003] sources.roads: vector source missing required field "
    '"url" or "tiles"\n'
    "  --> style.json\n"
)
_STYL_W002 = (
    'warning[W002] layers[0].layout.visibility: layer "x" is permanently invisible\n'
)


def _fake_run(result: Any) -> Any:
    """A subprocess.run stand-in returning a canned completion."""

    def run(*args: Any, **kwargs: Any) -> Any:
        return result

    return run


def _explode(*args: Any, **kwargs: Any) -> Any:
    """Sentinel: subprocess.run must never be reached."""
    raise AssertionError("subprocess.run must not be called")


class TestStylRunner:
    """run_styl semantics: graceful absence, E/W split, ignore list
    (plain pytest class — the ``monkeypatch`` fixture needs pytest-style
    injection, not unittest-style)."""

    def test_absent_binary_returns_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(validation, "_styl_binary", lambda: None)
        assert validation.run_styl(deepcopy(SUBSET_RASTER)) is None

    def test_clean_exit_means_no_findings(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(validation, "_styl_binary", lambda: "/usr/bin/styl")
        monkeypatch.setattr(
            validation.subprocess,
            "run",
            _fake_run(SimpleNamespace(returncode=0, stdout="", stderr="")),
        )
        assert validation.run_styl(deepcopy(SUBSET_RASTER)) == validation.StylResult(
            [], []
        )

    def test_e_code_violations_are_errors(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(validation, "_styl_binary", lambda: "/usr/bin/styl")
        monkeypatch.setattr(
            validation.subprocess,
            "run",
            _fake_run(SimpleNamespace(returncode=1, stdout=_STYL_E003, stderr="")),
        )
        result = validation.run_styl(deepcopy(SUBSET_RASTER))
        assert result is not None
        assert result.errors == [
            (
                "E003 sources.roads: vector source missing required field "
                '"url" or "tiles"'
            )
        ]
        assert result.warnings == []

    def test_ignored_codes_are_filtered(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(validation, "_styl_binary", lambda: "/usr/bin/styl")
        monkeypatch.setattr(
            validation.subprocess,
            "run",
            _fake_run(
                SimpleNamespace(returncode=1, stdout=_STYL_E003 + _STYL_W002, stderr="")
            ),
        )
        result = validation.run_styl(
            deepcopy(SUBSET_RASTER), ignored_rules=("E003", "W002")
        )
        assert result == validation.StylResult([], [])

    def test_star_skips_entirely(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(validation, "_styl_binary", lambda: "/usr/bin/styl")
        monkeypatch.setattr(validation.subprocess, "run", _explode)
        assert (
            validation.run_styl(deepcopy(SUBSET_RASTER), ignored_rules=("*",)) is None
        )

    def test_timeout_degrades_to_warning(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(validation, "_styl_binary", lambda: "/usr/bin/styl")

        def run(command: Any, **kwargs: Any) -> Any:
            raise subprocess.TimeoutExpired(cmd=command, timeout=10)

        monkeypatch.setattr(validation.subprocess, "run", run)
        result = validation.run_styl(deepcopy(SUBSET_RASTER))
        assert result is not None
        assert result.errors == []
        assert any("timed out" in warning for warning in result.warnings)

    def test_tool_error_degrades_to_warning(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(validation, "_styl_binary", lambda: "/usr/bin/styl")
        monkeypatch.setattr(
            validation.subprocess,
            "run",
            _fake_run(SimpleNamespace(returncode=2, stdout="", stderr="boom")),
        )
        result = validation.run_styl(deepcopy(SUBSET_RASTER))
        assert result is not None
        assert result.errors == []
        assert any("tool error" in warning for warning in result.warnings)

    def test_unparsable_output_degrades_to_warning(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(validation, "_styl_binary", lambda: "/usr/bin/styl")
        monkeypatch.setattr(
            validation.subprocess,
            "run",
            _fake_run(SimpleNamespace(returncode=1, stdout="total garbage", stderr="")),
        )
        result = validation.run_styl(deepcopy(SUBSET_RASTER))
        assert result is not None
        assert result.errors == []
        assert any("unparsable" in warning for warning in result.warnings)


@pytest.mark.django_db
class TestStylSaveGate:
    """MapLayer.clean() and the seed upsert block on non-ignored E-codes."""

    def _with_styl(
        self, monkeypatch: pytest.MonkeyPatch, stdout: str, returncode: int = 1
    ) -> None:
        monkeypatch.setattr(validation, "_styl_binary", lambda: "/usr/bin/styl")
        monkeypatch.setattr(
            validation.subprocess,
            "run",
            _fake_run(SimpleNamespace(returncode=returncode, stdout=stdout, stderr="")),
        )

    def test_e_code_blocks_save(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self._with_styl(monkeypatch, _STYL_E003)
        layer = _unsaved("stye", profile="full", style=deepcopy(FULL_CIRCLE))
        with pytest.raises(ValidationError) as excinfo:
            layer.clean()
        message = str(excinfo.value.message_dict["style"])
        assert "styl:" in message
        assert "E003" in message

    def test_ignore_list_bypasses(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self._with_styl(monkeypatch, _STYL_E003)
        layer = _unsaved("styi", profile="full", style=deepcopy(FULL_CIRCLE))
        layer.styl_ignored_rules = ["E003"]
        layer.clean()

    def test_star_skips_subprocess(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(validation, "_styl_binary", lambda: "/usr/bin/styl")
        monkeypatch.setattr(validation.subprocess, "run", _explode)
        layer = _unsaved("stys", profile="full", style=deepcopy(FULL_CIRCLE))
        layer.styl_ignored_rules = ["*"]
        layer.clean()

    def test_w_codes_surface_next_to_blocking_e(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._with_styl(monkeypatch, _STYL_E003 + _STYL_W002)
        layer = _unsaved("styw", profile="full", style=deepcopy(FULL_CIRCLE))
        with pytest.raises(ValidationError) as excinfo:
            layer.clean()
        message = str(excinfo.value.message_dict["style"])
        assert "E003" in message
        assert "warnings:" in message
        assert "W002" in message

    def test_w_codes_alone_never_block(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self._with_styl(monkeypatch, _STYL_W002)
        layer = _unsaved("styw2", profile="full", style=deepcopy(FULL_CIRCLE))
        layer.clean()

    def test_absent_binary_skips_silently(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(validation, "_styl_binary", lambda: None)
        monkeypatch.setattr(validation.subprocess, "run", _explode)
        layer = _unsaved("styn", profile="full", style=deepcopy(FULL_CIRCLE))
        layer.clean()

    def test_seed_gate_blocks_on_styl_error(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._with_styl(monkeypatch, _STYL_E003)
        command = Command()
        parent = {
            "slug": "styseed",
            "role": MapLayer.Role.overlay,
            "name": "StySeed",
            "style": deepcopy(FULL_CIRCLE),
        }
        with pytest.raises(CommandError, match="E003"):
            command._seed_layer(parent, parent, {}, {}, {}, MapCoverage())

    def test_seed_star_ignores_styl(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(validation, "_styl_binary", lambda: "/usr/bin/styl")
        monkeypatch.setattr(validation.subprocess, "run", _explode)
        command = Command()
        parent = {
            "slug": "styseed2",
            "role": MapLayer.Role.overlay,
            "name": "StySeed2",
            "style": deepcopy(SUBSET_RASTER),
            "profile": MapLayer.Profile.subset,
            "version": SUBSET_REVISION,
            "styl_ignored_rules": ["*"],
        }
        created, _ = command._seed_layer(parent, parent, {}, {}, {}, MapCoverage())
        assert created == 1

    def test_sweep_fails_on_styl_e_code(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self._with_styl(monkeypatch, _STYL_E003)
        _make("stysweep", profile="full", style=deepcopy(FULL_CIRCLE))
        stderr = io.StringIO()
        with pytest.raises(CommandError, match="style violation"):
            call_command("validate_map_styles", stderr=stderr)
        assert "E003" in stderr.getvalue()  # details name the row and code

    def test_sweep_passes_on_w_codes_only(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._with_styl(monkeypatch, _STYL_W002)
        _make("stysweep2", profile="full", style=deepcopy(FULL_CIRCLE))
        call_command("validate_map_styles")  # W-codes never block


class TransportModeExtrasParityTests(SimpleTestCase):
    """The GTFS↔category pairing exists twice ON PURPOSE: code-side
    (``seed_lib.TRANSPORT_MODES`` — the fast path the style builds from,
    no DB round-trip) and data-side (``categories.0022`` mirrors the
    basic route type into each mode child's ``extra`` under
    ``gtfs_route_type`` — admin/other apps can read it). This test keeps
    the two from drifting apart. Parity is by GTFS CODE: the kind slugs
    were renamed to Transitland basic route type names
    (``categories.0025``), so the historical migration dict carries the
    old slugs while seed_lib carries the new ones — the codes are the
    contract.
    """

    def test_migration_modes_match_seed_lib_table(self) -> None:
        import importlib

        from server.apps.basemaps.seed_lib import TRANSPORT_MODES

        # digit-leading module name — plain import syntax cannot express it
        migration = importlib.import_module(
            "server.apps.categories.migrations.0022_transport_mode_colors"
        )

        # every basic GTFS type is covered on both sides, exactly once
        seed_lib_codes = [code for _slug, code in TRANSPORT_MODES]
        migration_codes = [codes[1] for codes in migration.MODES.values()]
        assert sorted(seed_lib_codes) == sorted(migration_codes)
        assert len(set(seed_lib_codes)) == len(seed_lib_codes)
        # each seed_lib mode carries its historical code under its new slug
        seed_lib_by_code = {code: slug for slug, code in TRANSPORT_MODES}
        for _color, code in migration.MODES.values():
            assert seed_lib_by_code[code], f"code {code} missing in seed_lib"
        # the extras key name is stable API for other readers
        assert migration.GTFS_EXTRA_KEY == "gtfs_route_type"


def _interpolated(expr: list[Any], zoom: float) -> float:
    """Value of an ``["interpolate", ["linear"], ["zoom"], z0, v0, …]``
    expression at ``zoom`` (clamped to the outer stops)."""
    assert expr[:3] == ["interpolate", ["linear"], ["zoom"]]
    stops = list(zip(expr[3::2], expr[4::2], strict=True))
    first_z, first_v = stops[0]
    if zoom <= first_z:
        return float(first_v)
    for (z0, v0), (z1, v1) in itertools.pairwise(stops):
        if zoom <= z1:
            return float(v0) + (float(v1) - float(v0)) * (zoom - z0) / (z1 - z0)
    return float(stops[-1][1])


class TransportBasemapBlockTests(SimpleTestCase):
    """The overlay's BASEMAP presence: "my POIs, not the basemap's"
    (owner 2026-11-17). config.basemap blocks compose into basemap
    documents at SERVE time (and in the CI dump); always-replace rides
    the wd-basemap-<slug>-* layer-id namespace — no replaces list."""

    def test_block_contract(self) -> None:
        from server.apps.basemaps.seed_lib import (
            TRANSPORT_BASEMAP_SPRITE_ID,
            TRANSPORT_STYLE,
            _transport_presence_rail_filter,
            transport_presence_style,
            ungated_filter,
        )

        block = transport_presence_style()
        # own sprite id (add-once ids must not collide with the overlay's)
        assert block["sprite"][0]["id"] == TRANSPORT_BASEMAP_SPRITE_ID
        assert block["sprite"][0]["id"] != "wd-transport"
        # namespaced layer ids — the always-replace contract prefix. The
        # selection plate comes FIRST: it sits below its icon twin and
        # the icon, which always draws and paints over it.
        ids = [layer["id"] for layer in block["layers"]]
        assert ids == [
            "wd-basemap-transit-stations-other-hover",
            "wd-basemap-transit-stations-other-selected",
            "wd-basemap-transit-stations-other-selected-icon",
            "wd-basemap-transit-stations-other",
            "wd-basemap-transit-stations-hover",
            "wd-basemap-transit-stations-selected",
            "wd-basemap-transit-stations-selected-icon",
            "wd-basemap-transit-stations",
            # the plain rail/metro halts — their own band since 2026-12-27
            "wd-basemap-transit-stations-halts-hover",
            "wd-basemap-transit-stations-halts-selected",
            "wd-basemap-transit-stations-halts-selected-icon",
            "wd-basemap-transit-stations-halts",
            "wd-basemap-transit-stops-hover",
            "wd-basemap-transit-stops-selected",
            "wd-basemap-transit-stops-selected-icon",
            "wd-basemap-transit-stops",
        ]
        (
            _other_hover,
            _other_plate,
            _other_twin,
            _other,
            _hover,
            plate,
            _twin,
            icon,
            *_rest,
        ) = block["layers"]
        # SELECTION PLATE (owner 2026-11-27): a selected passive station
        # gets the same ring a selected overlay station gets. The overlay
        # plate's own contract and its exact paint — white circle,
        # FIXED-accent ring, BOTH opacities gated on feature-state
        # selected (an ungated stroke renders for EVERY feature: the
        # 2026-11-07 ring storm). Same source and filter as the icon, so
        # the feature-state the click pipeline writes to the clicked
        # station reaches the plate.
        overlay_plate = next(
            layer
            for layer in TRANSPORT_STYLE["layers"]
            if layer["id"] == "transport-stops-selected"
        )
        assert plate["type"] == "circle"
        assert plate["source"] == icon["source"] == "wd-basemap-transitland-stops"
        # the plate takes the icon's stations/mode filter WITHOUT its zoom
        # floors and carries no floor itself (a station picked below its
        # floor shows ring + icon, owner 2026-12-24)
        # (the top layer keeps the ROUTE-RICH stations since 2026-12-27;
        # the plain halts are their own band)
        assert icon["filter"] == _transport_presence_rail_filter(main=True)
        assert plate["filter"] == ungated_filter(icon["filter"])
        assert "minzoom" not in plate
        for key in ("circle-opacity", "circle-stroke-opacity"):
            assert plate["paint"][key] == overlay_plate["paint"][key], key
            assert plate["paint"][key][2:] == [1, 0], f"{key} must be gated"
        for key in ("circle-color", "circle-stroke-color", "circle-stroke-width"):
            assert plate["paint"][key] == overlay_plate["paint"][key], key
        # stations only, banded by mode from z12 (rail/metro) — LATER than
        # the overlay floor in the busy bands (owner 2026-12-24: "main
        # transport a bit earlier", the rest zoomed in)
        # the MAIN stations: the top tier from z13 (advisor 2026-12-27 —
        # a station must not cull a town label at z12; below z13 they draw
        # in the halts band)
        assert icon["minzoom"] == 13
        assert icon["filter"][:2] == ["all", ["==", ["get", "location_type"], 1]]
        # COLLISION-AWARE since 2026-12-24 ("it should not collide"):
        # the least important station yields, the name drops before the
        # icon (``text-optional``), neither evicts the labels above it
        layout = icon["layout"]
        # …and the RAIL/METRO layer (this one) is collision-aware too (two
        # records of one station never draw twice) but the FIRST-placed
        # layer of the style (``top`` placement — advisor 2026-12-24: Bern
        # HB lost its box to the "Bern" label at z13)
        assert "icon-allow-overlap" not in layout
        assert layout["icon-padding"] == 3
        assert not layout.get("icon-ignore-placement", False)
        assert icon["metadata"] == {"wd:placement": "top"}
        other_layout = block["layers"][3]["layout"]
        assert not other_layout.get("icon-allow-overlap", False)
        assert layout["text-optional"] is True
        assert "text-field" in layout  # icon + name in ONE symbol layer
        # rail/metro sort ahead of tram, then everything else
        sort_key = layout["symbol-sort-key"]
        # (the mode rank minus a route-richness bonus below one rank)
        assert sort_key[0] == "-"
        sort_key = sort_key[1]
        assert sort_key[0] == "case"
        conditions, ranks = sort_key[1:-1:2], sort_key[2:-1:2]
        assert all(condition[0] == "any" for condition in conditions)
        # one rank per mode, rail first (the tightest sort key wins the
        # collision), everything else — bus "stations" — after the last
        assert ranks == list(range(len(ranks)))
        assert sort_key[-1] > ranks[-1]
        # the icon chain uses the BASEMAP sprite prefix, not the overlay's
        names = icon["layout"]["icon-image"][2:-1:2]
        assert names and all(
            n.startswith(TRANSPORT_BASEMAP_SPRITE_ID + ":") for n in names
        )
        # a PRESENCE style document: spec-legal root keys only —
        # placement is ALWAYS the keeper-label band (a presence block
        # carries no slot); no custom root keys
        assert "slot" not in block
        assert block["version"] == 8
        assert "glyphs" in block

    def test_presence_layer_prefix_is_the_one_namespace(self) -> None:
        """Every presence layer id sits under its family's always-replace
        prefix — the ONE namespace the frontend hides and the admin
        preview strips by (seed_lib ``presence_layer_prefix``)."""
        from server.apps.basemaps.seed_lib import (
            accommodations_presence_style,
            presence_layer_prefix,
            transport_presence_style,
        )

        # the legacy alias: transport predates the slug-named namespace
        assert presence_layer_prefix("transport-stops") == "wd-basemap-transit-"
        assert presence_layer_prefix("accommodations") == "wd-basemap-accommodations-"
        assert presence_layer_prefix("huts") == "wd-basemap-huts-"
        assert all(
            layer["id"].startswith("wd-basemap-transit-")
            for layer in transport_presence_style()["layers"]
        )
        assert all(
            layer["id"].startswith("wd-basemap-accommodations-")
            for layer in accommodations_presence_style()["layers"]
        )

    def test_accommodations_tile_query_is_shared(self) -> None:
        """The interactive accommodations overlay and its passive presence
        request the SAME tiles: one URL means one cache entry, so
        toggling the overlay reuses what the presence already fetched."""
        from server.apps.basemaps.seed_lib import (
            ACCOMMODATIONS_STYLE,
            accommodations_presence_style,
        )

        overlay = ACCOMMODATIONS_STYLE["sources"]["wd-accommodations"]["tiles"]
        presence = accommodations_presence_style()["sources"][
            "wd-basemap-accommodations"
        ]["tiles"]
        assert overlay == presence
        assert "cache_ttl_days=1" in overlay[0]

    def test_dump_presence_blocks_follow_the_serve_order(self) -> None:
        """The CI dump composes the presence blocks the way production
        does: ordered by slug (api.basemap_composition) and keyed by
        slug — a style document's ``name`` is optional and must not
        decide whether a block is validated."""
        from server.apps.basemaps import seed_lib as lib
        from server.apps.basemaps.management.commands.dump_map_styles import (
            _presence_blocks,
        )
        from server.apps.basemaps.management.commands.map_seed import LAYERS

        # the twelve seeded families in serve order (the cross-family
        # collision priority, highest first) — the ten POI rows are
        # template-bound and bound here from the code-side template
        assert [slug for slug, _style in _presence_blocks(LAYERS)] == list(
            lib.PRESENCE_SERVE_ORDER
        )
        assert lib.PRESENCE_SERVE_ORDER[4:] == (
            "restaurant-presence",
            "tourism-presence",
            "groceries-presence",
            "shopping-presence",
            "services-presence",
            "finance-presence",
            "utilities-presence",
            "automotive-presence",
        )
        poi = dict(_presence_blocks(LAYERS))["restaurant-presence"]
        assert [layer["id"] for layer in poi["layers"]] == [
            "wd-basemap-restaurant-hover",
            "wd-basemap-restaurant-selected",
            "wd-basemap-restaurant-selected-icon",
            "wd-basemap-restaurant-icons",
            "wd-basemap-restaurant-minor-hover",
            "wd-basemap-restaurant-minor-selected",
            "wd-basemap-restaurant-minor-selected-icon",
            "wd-basemap-restaurant-minor-icons",
        ]
        fake: list[dict[str, Any]] = [
            {
                "slug": "b-presence",
                "role": "presence",
                "style": {"version": 8, "layers": [{"id": "x"}]},
            },
            {
                "slug": "a-presence",
                "role": "presence",
                "style": {"version": 8, "name": "A", "layers": [{"id": "y"}]},
            },
            {"slug": "overlay", "role": "overlay", "style": {"layers": [{"id": "z"}]}},
            {"slug": "empty-presence", "role": "presence", "style": {"layers": []}},
        ]
        # the name-less block is still a block; overlays and empty styles
        # are not; slugs the serve order does not name sort last, by slug
        assert [slug for slug, _style in _presence_blocks(fake)] == [
            "a-presence",
            "b-presence",
        ]

    def test_a_revision_less_tile_source_keeps_its_hash(self) -> None:
        """A function-body revision is a version input only for the tile
        sources that HAVE one: appending ``revision:0`` for all the others
        rotated every tile version — and with it every overlay's style
        token — once on deploy, for nothing but a cold CDN cache."""
        import hashlib
        from unittest.mock import patch

        from server.apps.basemaps import tile_assets

        fake: dict[str, dict[str, Any]] = {
            "plain": {"deps": []},
            "bumped": {"deps": [], "revision": 3},
        }
        with patch.dict(tile_assets.VERSIONED_TILE_SOURCES, fake, clear=True):
            versions = tile_assets._computed_tile_versions()
        assert versions["plain"] == hashlib.sha256(b"").hexdigest()[:16]
        assert versions["bumped"] == hashlib.sha256(b"revision:3").hexdigest()[:16]

    def test_selection_plates_take_the_category_colour(self) -> None:
        """The design review's "category ring" never showed: the plate
        colours tested the feature-state colour with ``boolean`` — a TYPE
        assertion in MapLibre expressions ("is this a boolean?"), not an
        existence test — so the string the frontend writes always fell
        through to the fixed fallback. ``to-boolean`` is the existence
        test. Sweeps every style the seed library defines."""
        from server.apps.basemaps import seed_lib as lib

        def paints(value: object, path: str = "") -> list[tuple[str, list[Any]]]:
            # every circle-colour / ring-colour expression in the document
            found: list[tuple[str, list[Any]]] = []
            if isinstance(value, dict):
                for key, item in value.items():
                    if key in ("circle-color", "circle-stroke-color") and isinstance(
                        item, list
                    ):
                        found.append((f"{path}.{key}", item))
                    else:
                        found.extend(paints(item, f"{path}.{key}"))
            elif isinstance(value, list):
                for i, item in enumerate(value):
                    found.extend(paints(item, f"{path}[{i}]"))
            return found

        checked = 0
        documents: dict[str, object] = {
            name: value
            for name, value in vars(lib).items()
            if not name.startswith("_") and isinstance(value, (dict, list))
        }
        # the presence styles are built by functions, not module globals
        documents["<accommodations_presence_style>"] = (
            lib.accommodations_presence_style()
        )
        documents["<transport_presence_style>"] = lib.transport_presence_style()
        # the code-side templates ride in vars(lib) already (STYLE_TEMPLATES
        # is keyed (slug, profile); its values are the documents)
        for name, value in sorted(documents.items()):
            if not (isinstance(value, dict) and "layers" in value) and not (
                isinstance(value, dict)
                and all(isinstance(v, dict) for v in value.values())
            ):
                continue
            for path, expression in paints(value):
                flat = json.dumps(expression)
                if '"feature-state"' not in flat or '"color"' not in flat:
                    continue
                checked += 1
                assert '["boolean", ["feature-state", "color"]' not in flat, (
                    name,
                    path,
                )
                assert '["to-boolean", ["feature-state", "color"]]' in flat, (
                    name,
                    path,
                )
        # Six plates take the category colour: the accommodations
        # overlay plate, the accommodations presence plate, and — since
        # the ten amenity overlays share ONE template — the POI overlay
        # template's plate and the POI presence template's TWO plates
        # (primary and minor band)
        # (STYLE_TEMPLATES is walked too: its values are documents). The
        # sixth condition — the huts overlay's plate — is corrected for
        # consistency only: its tile source has no ``color`` property
        # (only type_standard_color / type_reduced_color), so the frontend
        # writes ``color: null`` and that plate keeps the fixed fallback.
        # (Before the conversion the ten amenity plates counted one by
        # one: 13 in total.)
        assert checked == 6, checked

    def test_keeper_band_covers_the_liberty_basemap(self) -> None:
        """The fallback basemap (wd-outdoor-base-ofm-hill, Liberty-derived)
        names its keepers differently and lists them the other way round:
        Liberty draws the peak labels FIRST, under everything, so "before
        the first keeper layer" was the bottom of its label stack and the
        presence drew under every label (owner 2026-11-28). Its fixture
        moves the four peak layers up next to the city labels; the band
        knows the Liberty PEAK ids — and only those: ``label_city`` would
        also match the visible world-satellite-hybrid basemap."""
        from server.apps.basemaps.management.commands.map_seed import _fixture_style
        from server.apps.basemaps.seed_lib import KEEPER_LABEL_PREFIXES

        assert "peak-rank" in KEEPER_LABEL_PREFIXES
        assert "label_city" not in KEEPER_LABEL_PREFIXES
        ids = [
            layer["id"]
            for layer in _fixture_style("wd-outdoor-base-ofm-hill")["layers"]
        ]
        peaks = [layer_id for layer_id in ids if layer_id.startswith("peak-")]
        assert len(peaks) == 4
        village = ids.index("label_village")
        # the peak block sits immediately BEFORE the village labels in the
        # list (so it draws under them) and right after the village dots
        # (drawn over them) — the first keeper layer in style order. The
        # fallback is not rank-split (its ``village`` class has no cut):
        # overlays stay below every village label there, as before.
        assert ids[village - 4 : village] == peaks
        assert ids[village - 5] == "village-dot"
        assert ids.index("label_city") > village

    def test_compose_anchors_into_the_slot_anchor(self) -> None:
        from server.apps.basemaps.seed_lib import (
            compose_basemap_style,
            transport_presence_style,
        )

        empty: dict[str, Any] = {}
        doc: dict[str, Any] = {
            "version": 8,
            "sources": {},
            "layers": [
                {"id": "background", "type": "background", "layout": empty},
                {"id": "road_path_oneway_symbol", "type": "symbol", "layout": empty},
                {"id": "later", "type": "symbol", "layout": empty},
            ],
        }
        anchors: dict[str, Any] = {
            "routes": {"before": "road_path_oneway_symbol"},
        }
        block = {**transport_presence_style(), "slot": "routes"}
        out = compose_basemap_style(doc, [block], anchors=anchors)
        ids = [layer["id"] for layer in out["layers"]]
        # inserted BEFORE the slot anchor — the freed native POI slot
        assert ids == [
            "background",
            # the low tier of a basemap without any label layer: still
            # below the high tier (it loses the collisions)
            "wd-basemap-transit-stops-hover",
            "wd-basemap-transit-stops",
            "wd-basemap-transit-stations-other-hover",
            "wd-basemap-transit-stations-other-selected",
            "wd-basemap-transit-stations-other-selected-icon",
            "wd-basemap-transit-stations-other",
            "wd-basemap-transit-stops-selected",
            "wd-basemap-transit-stops-selected-icon",
            # no keeper here: the plain halts sit right above the high tier
            # (their slot, the overlays', is the keeper band's bottom)
            "wd-basemap-transit-stations-halts-hover",
            "wd-basemap-transit-stations-halts-selected",
            "wd-basemap-transit-stations-halts-selected-icon",
            "wd-basemap-transit-stations-halts",
            "road_path_oneway_symbol",
            "later",
            # the route-rich rail/metro stations: the END of the style (top tier)
            "wd-basemap-transit-stations-hover",
            "wd-basemap-transit-stations-selected",
            "wd-basemap-transit-stations-selected-icon",
            "wd-basemap-transit-stations",
        ]

    def test_compose_falls_back_to_the_label_band(self) -> None:
        """No anchors (anchorless basemap) → the label band."""
        from server.apps.basemaps.seed_lib import (
            compose_basemap_style,
            transport_presence_style,
        )

        doc: dict[str, Any] = {
            "version": 8,
            "layers": [
                {"id": "bg", "type": "background"},
                {
                    "id": "place-label",
                    "type": "symbol",
                    "layout": {"text-field": "x"},
                },
            ],
        }
        out = compose_basemap_style(doc, [transport_presence_style()])
        ids = [layer["id"] for layer in out["layers"]]
        # the whole block, hover plate first, starts at the label band
        assert ids.index("wd-basemap-transit-stations-other-hover") == 1
        assert ids.index("wd-basemap-transit-stations-other-selected") == 2
        assert ids.index("wd-basemap-transit-stations-other") == 4
        # the rail/metro stations ride the top tier: the end of the list
        assert ids[-4:] == [
            "wd-basemap-transit-stations-hover",
            "wd-basemap-transit-stations-selected",
            "wd-basemap-transit-stations-selected-icon",
            "wd-basemap-transit-stations",
        ]

    def test_compose_falls_back_below_the_keeper_band(self) -> None:
        """Presence rows carry no slot: the block lands directly BELOW
        the keeper-label band — where the frontend places interactive
        overlays — not at the bottom of the label band (owner
        2026-11-27: a station icon hid behind a street name)."""
        from server.apps.basemaps.seed_lib import (
            compose_basemap_style,
            keeper_label_index,
            presence_cap_index,
            transport_presence_style,
        )

        doc: dict[str, Any] = {
            "version": 8,
            "layers": [
                {"id": "bg", "type": "background"},
                {
                    "id": "road_minor_label",
                    "type": "symbol",
                    "layout": {"text-field": "x"},
                },
                {
                    "id": "water_area_label_rank_5",
                    "type": "symbol",
                    "layout": {"text-field": "x"},
                },
                # the MTK order since 2026-12-27: the rank-≥15 place
                # labels, then the keepers above them
                {
                    "id": "place_point_label_rank_3_ge15",
                    "type": "symbol",
                    "layout": {"text-field": "x"},
                },
                {
                    "id": "place_line_label_rank_3",
                    "type": "symbol",
                    "layout": {"text-field": "x"},
                },
                {
                    "id": "place_peak_label_rank_3",
                    "type": "symbol",
                    "layout": {"text-field": "x"},
                },
                {
                    "id": "place_point_label_rank_1",
                    "type": "symbol",
                    "layout": {"text-field": "x"},
                },
            ],
        }
        # compose_basemap_style MUTATES the document it is given (the
        # caller passes a copy) — keep the input to assert on it
        original = list(doc["layers"])
        out = compose_basemap_style(doc, [transport_presence_style()])
        assert [layer["id"] for layer in out["layers"]] == [
            "bg",
            # the LOW tier (standalone stops) sits below the street labels
            "wd-basemap-transit-stops-hover",
            "wd-basemap-transit-stops",
            "road_minor_label",
            "water_area_label_rank_5",
            # the HIGH tier: below the rank-≥15 labels (the presence cap)
            "wd-basemap-transit-stations-other-hover",
            "wd-basemap-transit-stations-other-selected",
            "wd-basemap-transit-stations-other-selected-icon",
            "wd-basemap-transit-stations-other",
            "wd-basemap-transit-stops-selected",
            "wd-basemap-transit-stops-selected-icon",
            "place_point_label_rank_3_ge15",
            "place_line_label_rank_3",
            # [the interactive overlays' slot] — then the plain halts,
            # just below it, above every keeper
            "wd-basemap-transit-stations-halts-hover",
            "wd-basemap-transit-stations-halts-selected",
            "wd-basemap-transit-stations-halts-selected-icon",
            "wd-basemap-transit-stations-halts",
            "place_peak_label_rank_3",
            "place_point_label_rank_1",
            # the route-rich rail/metro stations: the END of the style (top tier)
            "wd-basemap-transit-stations-hover",
            "wd-basemap-transit-stations-selected",
            "wd-basemap-transit-stations-selected-icon",
            "wd-basemap-transit-stations",
        ]
        # the anchor helpers: the FIRST keeper in style order (the
        # overlays' slot), the first village label (the presence cap)
        assert keeper_label_index(original) == 5
        assert presence_cap_index(original) == 3
        assert keeper_label_index([{"id": "bg"}]) is None

    def test_each_presence_mirrors_its_own_overlay(self) -> None:
        """The two families mirror their OWN overlay (owner 2026-11-27:
        "are they not on the same layer?"). The accommodations overlay's
        icons never claim space (2026-11-23 exemption) — so its presence
        doesn't either. The transport overlay's icons do — so the
        transport presence claims (test_block_contract)."""
        from server.apps.basemaps.seed_lib import (
            ACCOMMODATIONS_STYLE,
            TRANSPORT_STYLE,
            accommodations_presence_style,
        )

        def icon_layouts(
            style: dict[str, Any], *, twins: bool | None = None
        ) -> list[dict[str, Any]]:
            return [
                layer["layout"]
                for layer in style["layers"]
                if layer["type"] == "symbol"
                and "icon-image" in layer["layout"]
                and (twins is None or layer["id"].endswith("-selected-icon") == twins)
            ]

        layers = accommodations_presence_style()["layers"]
        plate, _twin, presence_icon = layers[1], layers[2], layers[3]
        assert plate["id"] == "wd-basemap-accommodations-selected"
        # its selection plate: the accommodations overlay plate's contract
        # — category ring from feature-state color with the fixed
        # fallback, BOTH opacities gated (every hut icon sits on this
        # source: an ungated stroke would ring them all) — on the icons
        # layer's own source and filter, below the icon
        overlay_plate = next(
            layer
            for layer in ACCOMMODATIONS_STYLE["layers"]
            if layer["id"] == "wd-accommodations-selected"
        )
        assert plate["type"] == "circle"
        assert plate["source"] == presence_icon["source"]
        assert plate["filter"] == presence_icon["filter"]
        for key in ("circle-opacity", "circle-stroke-opacity", "circle-stroke-color"):
            assert plate["paint"][key] == overlay_plate["paint"][key], key
        # the ring is cut for the SMALL presence glyph (10 → 12 px):
        # half the glyph + 3 px, a ladder of its own instead of the
        # overlay plate's (scaled expressions for the overlay's big icons)
        radius = plate["paint"]["circle-radius"]
        assert radius[:3] == ["interpolate", ["linear"], ["zoom"]]
        assert radius[3:] == [12, 7.99, 16, 8.5, 17, 9.0]
        assert [_interpolated(radius, zoom) for zoom in (12, 16, 17)] == [
            7.99,
            8.5,
            9.0,
        ]
        # since 2026-12-24 the presence is collision-aware ("it should not
        # collide")
        assert not presence_icon["layout"].get("icon-allow-overlap", False)
        assert not presence_icon["layout"].get("icon-ignore-placement", False)
        assert "text-field" not in presence_icon["layout"]
        # the overlay's RAW icons are collision-active too; the exempt
        # layers are the selected-icon twin (the one place that must
        # show) and — since 2026-12-28 — the clusters (always drawn,
        # never claiming: a collision-aware cluster was culled by the
        # village label it sits under, Meiringen z11.7)
        clusters = next(
            layer
            for layer in ACCOMMODATIONS_STYLE["layers"]
            if layer["id"] == "wd-accommodations-clusters"
        )
        assert clusters["layout"]["icon-ignore-placement"] is True
        assert clusters["layout"]["icon-allow-overlap"] is True
        assert all(
            not layer["layout"].get("icon-ignore-placement", False)
            for layer in ACCOMMODATIONS_STYLE["layers"]
            if layer["type"] == "symbol"
            and "icon-image" in layer["layout"]
            and not layer["id"].endswith("-selected-icon")
            and not layer["id"].endswith("-clusters")
        )
        assert all(
            layout["icon-ignore-placement"] is True
            for layout in icon_layouts(ACCOMMODATIONS_STYLE, twins=True)
        )
        # the transport overlay's icon bands up to z16 are collision-
        # active AND claim space (only the z17 detail band is exempt)
        overlay_bands = icon_layouts(TRANSPORT_STYLE)
        assert any("icon-ignore-placement" not in layout for layout in overlay_bands)

    def test_compose_merges_sprite_and_sources_without_collisions(self) -> None:
        from server.apps.basemaps.seed_lib import (
            TRANSPORT_BASEMAP_SPRITE_ID,
            compose_basemap_style,
            transport_presence_style,
        )

        doc: dict[str, Any] = {
            "version": 8,
            "sprite": [{"id": "ofm", "url": "x"}],
            "sources": {"openmaptiles": {"type": "vector"}},
            "layers": [],
        }
        out = compose_basemap_style(doc, [transport_presence_style()])
        assert [s["id"] for s in out["sprite"]] == [
            "ofm",
            TRANSPORT_BASEMAP_SPRITE_ID,
        ]
        assert "wd-basemap-transitland-stops" in out["sources"]
        assert "openmaptiles" in out["sources"]


#: The presence stack directly below the keeper-label band of the wodore
#: vector basemaps: five blocks in slug order, four layers each (the
#: selection plate, its icon twin, the icon the plate sits below; the
#: labels claim their space).
#: The ten POI families (restaurant, health_and_emergency,
#: outdoor_services — openspec map-style-templates PR C) are template-bound
#: rows composed like the hand-authored two.
#: Needles per mode in a flat route-type ``case`` chain
#: (``seed_lib._route_type_conditions``).
ROUTE_NEEDLES: int = 7

#: The seven low-tier presence families (owner 2026-12-27), LOWEST
#: priority first — the serve order reversed (tourism leads the tier
#: since the advisor round of 2026-12-27: major sights beat shops). Each
#: contributes its dead main band and its minor band's plate and twin to
#: the HIGH stack (circles and matches-nothing twins take no collision)
#: and its minor icons with their hover plate to the LOW stack.
LOW_TIER_PRESENCE_FAMILIES: tuple[str, ...] = (
    "automotive",
    "utilities",
    "finance",
    "services",
    "shopping",
    "groceries",
    "tourism",
)

#: See the stacks below.
PRESENCE_STACK: list[str] = [
    # HIGH tier, directly below the keeper band, lowest priority first (a
    # LATER layer is placed first and wins a collision): the seven
    # low-tier families < restaurant < outdoor services < accommodations
    # < health facilities < transit stations —
    # ``seed_lib.PRESENCE_SERVE_ORDER`` reversed. Only the primary bands'
    # icon layers are here; the minor bands' icons sit in the low tier
    # below (their plates and icon twins stay with the block).
    *(
        f"wd-basemap-{family}-{suffix}"
        for family in LOW_TIER_PRESENCE_FAMILIES
        for suffix in (
            "hover",
            "selected",
            "selected-icon",
            "icons",
            "minor-selected",
            "minor-selected-icon",
        )
    ),
    "wd-basemap-restaurant-selected",
    "wd-basemap-restaurant-selected-icon",
    "wd-basemap-restaurant-minor-selected",
    "wd-basemap-restaurant-minor-selected-icon",
    "wd-basemap-outdoor_services-hover",
    "wd-basemap-outdoor_services-selected",
    "wd-basemap-outdoor_services-selected-icon",
    "wd-basemap-outdoor_services-icons",
    "wd-basemap-outdoor_services-minor-selected",
    "wd-basemap-outdoor_services-minor-selected-icon",
    "wd-basemap-accommodations-hover",
    "wd-basemap-accommodations-selected",
    "wd-basemap-accommodations-selected-icon",
    "wd-basemap-accommodations-icons",
    "wd-basemap-health_and_emergency-hover",
    "wd-basemap-health_and_emergency-selected",
    "wd-basemap-health_and_emergency-selected-icon",
    "wd-basemap-health_and_emergency-icons",
    "wd-basemap-health_and_emergency-minor-selected",
    "wd-basemap-health_and_emergency-minor-selected-icon",
    # the other modes' stations last of the high tier (the rail/metro
    # stations ride the TOP tier, the end of the whole style)
    "wd-basemap-transit-stations-other-hover",
    "wd-basemap-transit-stations-other-selected",
    "wd-basemap-transit-stations-other-selected-icon",
    "wd-basemap-transit-stations-other",
    "wd-basemap-transit-stops-selected",
    "wd-basemap-transit-stops-selected-icon",
]

#: The TOP tier: the END of the composed style, placed before every other
#: symbol layer (the route-rich rail/metro stations: collision-aware, yet
#: they win against every label and draw above the overlays).
PRESENCE_TOP_STACK: list[str] = [
    "wd-basemap-transit-stations-hover",
    "wd-basemap-transit-stations-selected",
    "wd-basemap-transit-stations-selected-icon",
    "wd-basemap-transit-stations",
]

#: Just BELOW the overlays' slot (advisor 2026-12-27): the plain rail/metro
#: halts, between the labels an active overlay may displace (place rank ≥
#: 15) and the keepers — they yield to an overlay icon and to every keeper.
PRESENCE_HALTS_STACK: list[str] = [
    "wd-basemap-transit-stations-halts-hover",
    "wd-basemap-transit-stations-halts-selected",
    "wd-basemap-transit-stations-halts-selected-icon",
    "wd-basemap-transit-stations-halts",
]

#: The LOW tier: the icon+name layers that compose BELOW the street
#: labels (bus stops, restaurants, practices, bike docks), lowest
#: priority first, in one run.
PRESENCE_LOW_STACK: list[str] = [
    *(
        f"wd-basemap-{family}-minor-{suffix}"
        for family in LOW_TIER_PRESENCE_FAMILIES
        for suffix in ("hover", "icons")
    ),
    # each hover plate rides its icons' tier, right below them
    "wd-basemap-restaurant-hover",
    "wd-basemap-restaurant-icons",
    "wd-basemap-restaurant-minor-hover",
    "wd-basemap-restaurant-minor-icons",
    "wd-basemap-outdoor_services-minor-hover",
    "wd-basemap-outdoor_services-minor-icons",
    "wd-basemap-health_and_emergency-minor-hover",
    "wd-basemap-health_and_emergency-minor-icons",
    "wd-basemap-transit-stops-hover",
    "wd-basemap-transit-stops",
]


@pytest.mark.django_db
class TestTransportBasemapServing:
    """Serve-time composition: the endpoint serves the composed basemap
    (never the bare fixture), overlays stay un-composed, and the
    immutable version token folds the contributing overlay rows."""

    def test_presence_sits_directly_below_the_keeper_band(self) -> None:
        """The passive presence reads like its interactive overlay (owner
        2026-11-27: "icon is behind label of street … are they not on
        the same layer?"): composed below the label stack from the
        rank-≥15 place labels up (advisor 2026-12-27), so the minor labels
        (roads, water, parks, lesser places) are placed after the icons
        and yield to them, while the village names from rank ≥ 15, every
        peak and the cities stay on top — and the interactive overlays
        sit between the two groups."""
        from django.core.management import call_command

        from server.apps.basemaps.seed_lib import KEEPER_LABEL_PREFIXES

        call_command("map_seed", verbosity=0)
        response = Client().get("/v1/map/styles/wd-outdoor-base-mtk-hill.json")
        assert response.status_code == 200
        layers = response.json()["layers"]
        ids = [layer["id"] for layer in layers]
        keeper = next(
            i for i, x in enumerate(ids) if x.startswith(KEEPER_LABEL_PREFIXES)
        )
        cap = ids.index("place_point_label_rank_3_ge15")
        # the HIGH tier lands at the cap in reverse priority order (the
        # last layer is placed first and wins) ...
        assert ids[cap - len(PRESENCE_STACK) : cap] == PRESENCE_STACK
        # ... the overlays' slot [here: the frontend inserts them before
        # the first keeper], the plain halts right under it, the keepers
        assert ids[cap : cap + 2] == [
            "place_point_label_rank_3_ge15",
            "place_line_label_rank_3",
        ]
        assert ids[cap + 2 : cap + 2 + len(PRESENCE_HALTS_STACK)] == (
            PRESENCE_HALTS_STACK
        )
        assert ids[cap + 2 + len(PRESENCE_HALTS_STACK)] == ids[keeper]
        # ... the LOW tier below the street labels: every street name is
        # placed first and wins, the stops and shops fill the gaps
        low = ids.index(PRESENCE_LOW_STACK[0])
        assert ids[low : low + len(PRESENCE_LOW_STACK)] == PRESENCE_LOW_STACK
        for street in ("road_minor_label", "road_major_label"):
            assert low + len(PRESENCE_LOW_STACK) <= ids.index(street)
        assert ids.index("road_minor_label") < cap - len(PRESENCE_STACK)
        # the MAIN rail/metro stations are the LAST layers of the style:
        # placed before every other symbol layer (Bern HB wins against
        # the city label at z13) — collision-aware, so two records of one
        # station never draw twice; the only named presence band
        assert ids[-len(PRESENCE_TOP_STACK) :] == PRESENCE_TOP_STACK
        icon = layers[-1]
        assert icon["id"] == "wd-basemap-transit-stations"
        assert "icon-allow-overlap" not in icon["layout"]
        assert not icon["layout"].get("icon-ignore-placement", False)
        assert icon["layout"]["icon-padding"] == 3
        assert icon["layout"]["text-size"][:3] == ["step", ["zoom"], 0]
        assert icon["layout"]["text-size"][3] == 13

    def test_presence_rows_are_seeded_without_a_slot(self) -> None:
        """A presence block always takes the keeper-band placement. The
        seed used to declare ``"slot": "routes"`` for the transport
        presence — inert only because no such slot row existed; with
        one, the block would drop below every label again."""
        from django.core.management import call_command

        from server.apps.basemaps.models import MapLayer

        call_command("map_seed", verbosity=0)
        for slug in ("transport-stops-presence", "accommodations-presence"):
            assert MapLayer.objects.get(slug=slug).slot is None, slug
        # the row metadata follows the real floors (rail/metro icons z12)
        assert MapLayer.objects.get(slug="transport-stops-presence").min_zoom == 12

    def test_presence_ignores_a_slot_and_a_nameless_style(self) -> None:
        """Robustness: a slot — on the row, or pasted into the stored
        document — must not move a presence block, and a style document
        without the optional ``name`` must not break the composition
        inputs; all of it runs on every basemap and catalog request."""
        from django.core.management import call_command
        from django.test.client import Client

        from server.apps.basemaps.models import MapLayer, MapSlot

        call_command("map_seed", verbosity=0)
        transport = MapLayer.objects.get(slug="transport-stops-presence")
        # ``routes`` is a seeded slot since the places/routes split
        transport.slot = MapSlot.objects.get(slug="routes")
        transport.save()
        accommodations = MapLayer.objects.get(slug="accommodations-presence")
        # ``name`` is optional in the MapLibre style spec
        assert accommodations.style is not None
        accommodations.style = {
            key: value for key, value in accommodations.style.items() if key != "name"
        }
        # a legacy root ``slot`` pasted into the stored document must not
        # reach the composer either (the style spec allows unknown root
        # keys — this basemap DOES have a `routes` anchor, so the block
        # would visibly move)
        accommodations.style["slot"] = "routes"
        accommodations.save()

        assert Client().get("/v1/map/layers").status_code == 200
        response = Client().get("/v1/map/styles/wd-outdoor-base-mtk-hill.json")
        assert response.status_code == 200
        ids = [layer["id"] for layer in response.json()["layers"]]
        # the slot moved nothing: every block still sits directly below
        # the rank-≥15 labels, in seed (slug) order
        cap = ids.index("place_point_label_rank_3_ge15")
        assert ids[cap - len(PRESENCE_STACK) : cap] == PRESENCE_STACK

    def test_admin_preview_replaces_the_family_presence(self) -> None:
        """The admin live preview strips the previewed overlay's PASSIVE
        presence from the composed basemap, as the live map does. The
        prefix lookup used to read the since-removed ``config.basemap``
        and had gone dead: overlay and presence drew doubled."""
        from django.core.management import call_command

        from server.apps.basemaps.models import MapLayer
        from server.apps.basemaps.preview import _compose_overlay_on_basemap

        call_command("map_seed", verbosity=0)
        overlay = MapLayer.objects.filter(slug="transport-stops").first()
        assert overlay is not None
        doc, basemap_slug, _warnings = _compose_overlay_on_basemap(
            {"version": 8, "sources": {}, "layers": []},
            overlay,
            "wd-outdoor-base-mtk-hill",
            "http://tiles.test",
        )
        assert basemap_slug == "wd-outdoor-base-mtk-hill"
        ids = [str(layer.get("id", "")) for layer in doc["layers"]]
        assert not any(layer_id.startswith("wd-basemap-transit-") for layer_id in ids)
        # the other family's presence stays
        assert "wd-basemap-accommodations-icons" in ids

    def test_admin_preview_of_a_presence_row_has_no_duplicate_ids(self) -> None:
        """The live editor edits a presence row's own document: the
        composition must leave that row's stored copy out, or every layer
        id appears twice once the editor's document is appended."""
        from django.core.management import call_command

        from server.apps.basemaps.models import MapLayer
        from server.apps.basemaps.preview import _compose_overlay_on_basemap

        call_command("map_seed", verbosity=0)
        row = MapLayer.objects.get(slug="transport-stops-presence")
        assert row.style is not None
        doc, _slug, _warnings = _compose_overlay_on_basemap(
            dict(row.style),
            row,
            "wd-outdoor-base-mtk-hill",
            "http://tiles.test",
        )
        ids = [str(layer.get("id", "")) for layer in doc["layers"]]
        assert len(ids) == len(set(ids)), "duplicate layer ids in the preview"
        # its own layers exactly once; the other family untouched
        assert ids.count("wd-basemap-transit-stations") == 1
        assert "wd-basemap-accommodations-icons" in ids

    def test_composition_revision_is_a_version_input(self) -> None:
        """A change to the composition CODE changes every composed body
        without touching a row: the revision must ride the version token,
        or an immutable ``?v=`` URL would serve the old stacking for a
        year."""
        from unittest.mock import patch

        from django.core.management import call_command
        from django.test.client import Client

        from server.apps.basemaps import api
        from server.apps.basemaps.models import MapLayer
        from server.apps.basemaps.seed_lib import STYLE_COMPOSITION_REVISION

        call_command("map_seed", verbosity=0)
        basemap = MapLayer.objects.get(slug="wd-outdoor-base-mtk-hill", spec="high")
        _blocks, inputs = api.basemap_composition(basemap)
        assert f"composition:{STYLE_COMPOSITION_REVISION}" in inputs
        before = (
            Client()
            .get("/v1/map/styles/wd-outdoor-base-mtk-hill.json")
            .headers["X-Map-Style-Version"]
        )
        with patch.object(api, "STYLE_COMPOSITION_REVISION", "bumped-for-the-test"):
            after = (
                Client()
                .get("/v1/map/styles/wd-outdoor-base-mtk-hill.json")
                .headers["X-Map-Style-Version"]
            )
        assert after != before

    def test_token_folds_the_presence_blocks_asset_versions(self) -> None:
        """The served body bakes the presence blocks' tile URLs — their
        ``&v=<asset version>`` included — into the basemap document. A
        tile-source revision bump must therefore rotate the BASMAP's token
        too; before, only the body cache moved and the immutable URL kept
        serving the old body (with the stale tile version) for up to a
        year."""
        from unittest.mock import patch

        from django.core.cache import cache
        from django.core.management import call_command
        from django.test.client import Client

        from server.apps.basemaps import tile_assets

        call_command("map_seed", verbosity=0)
        before = (
            Client()
            .get("/v1/map/styles/wd-outdoor-base-mtk-hill.json")
            .headers["X-Map-Style-Version"]
        )
        with patch.dict(
            tile_assets.VERSIONED_TILE_SOURCES["geoplaces"], {"revision": 99}
        ):
            cache.delete(tile_assets.ASSET_VERSIONS_CACHE_KEY)
            after = (
                Client()
                .get("/v1/map/styles/wd-outdoor-base-mtk-hill.json")
                .headers["X-Map-Style-Version"]
            )
        cache.delete(tile_assets.ASSET_VERSIONS_CACHE_KEY)
        assert after != before

    def test_an_edited_presence_row_previews_in_serve_order(self) -> None:
        """Editing a presence row in the live editor: its layers stack
        where the serve path puts them — slug order below the keeper band
        (accommodations below transport) — not simply on top of the other
        family."""
        from django.core.management import call_command

        from server.apps.basemaps.models import MapLayer
        from server.apps.basemaps.preview import _compose_overlay_on_basemap

        call_command("map_seed", verbosity=0)
        cases = (
            # edited row, the OTHER family's icon layer, is the edited one below it?
            ("accommodations-presence", "wd-basemap-transit-stations", True),
            ("transport-stops-presence", "wd-basemap-accommodations-icons", False),
        )
        for edited, other_icon, edited_below in cases:
            row = MapLayer.objects.get(slug=edited)
            assert row.style is not None
            doc, _slug, _warnings = _compose_overlay_on_basemap(
                dict(row.style), row, "wd-outdoor-base-mtk-hill", "http://tiles.test"
            )
            ids = [str(layer.get("id", "")) for layer in doc["layers"]]
            assert len(ids) == len(set(ids)), edited
            own = ids.index(row.style["layers"][0]["id"])
            other = ids.index(other_icon)
            # a LOWER index is lower in the stack (MapLibre draws the
            # later layer on top)
            assert (own < other) is edited_below, (edited, own, other)

    def test_fallback_basemap_stacks_presence_at_the_band(self) -> None:
        """On wd-outdoor-base-ofm-hill the presence must stack as
        everywhere else: below the peaks and the city/town/village labels,
        above contour, water and highway names."""
        from django.core.management import call_command
        from django.test.client import Client

        from server.apps.basemaps.seed_lib import KEEPER_LABEL_PREFIXES

        call_command("map_seed", verbosity=0)
        response = Client().get("/v1/map/styles/wd-outdoor-base-ofm-hill.json")
        assert response.status_code == 200
        ids = [layer["id"] for layer in response.json()["layers"]]
        keeper = next(
            i for i, x in enumerate(ids) if x.startswith(KEEPER_LABEL_PREFIXES)
        )
        assert ids[keeper] == "peak-rank1"
        # the plain halts sit right under the keeper band here (the
        # fallback has no rank-≥15 labels), every high tier under them
        halts_end = keeper - len(PRESENCE_HALTS_STACK)
        assert ids[halts_end:keeper] == PRESENCE_HALTS_STACK
        assert ids[halts_end - len(PRESENCE_STACK) : halts_end] == PRESENCE_STACK
        above = set(ids[keeper + 1 :])
        for minor in (
            "highway-name-major",
            "label_other",
            "water_name_point_label",
            "contour-labels",
        ):
            assert ids.index(minor) < halts_end - len(PRESENCE_STACK), (
                minor,
                ids.index(minor),
            )
        for major in ("label_village", "label_town", "label_city", "peak-minor"):
            assert major in above, major

    def test_presence_rows_stay_out_of_the_public_catalog(self) -> None:
        """Presence rows are composition internals: they leave through
        the STYLE endpoint (basemap composition) only. The catalog
        listing and the detail endpoint must not expose them — the
        frontend's overlay picker treats every catalog entry as a
        toggleable overlay and swapped an overlay's style for its
        presence row (seen live)."""
        from django.core.management import call_command
        from django.test.client import Client

        call_command("map_seed", verbosity=0)
        client = Client()

        slugs = {entry["slug"] for entry in client.get("/v1/map/layers").json()["data"]}
        assert "accommodations-presence" not in slugs
        assert "transport-stops-presence" not in slugs
        # the interactive overlays themselves stay listed
        assert "accommodations" in slugs
        assert "transport-stops" in slugs

        detail = client.get("/v1/map/layers/transport-stops-presence")
        assert detail.status_code == 404
        # …while the STYLE endpoint keeps serving the composed basemap
        basemap = client.get("/v1/map/styles/wd-outdoor-base-mtk-hill.json")
        assert basemap.status_code == 200
        assert any(
            layer["id"] == "wd-basemap-transit-stations"
            for layer in basemap.json()["layers"]
        )

    def test_basemap_style_serves_the_composed_document(self) -> None:
        from django.core.management import call_command

        from server.apps.basemaps.models import MapLayer

        call_command("map_seed", verbosity=0)
        response = Client().get("/v1/map/styles/wd-outdoor-base-ofm-hill.json")
        assert response.status_code == 200
        layers = [layer["id"] for layer in response.json()["layers"]]
        assert "wd-basemap-transit-stations" in layers
        # the native transit POIs are gone — ours replace them
        assert "poi_transit" not in layers
        # the injected sprite rides along
        sprites = {s["id"] for s in response.json()["sprite"]}
        assert "wd-basemap-transport" in sprites
        # B1 regression: NO duplicate layer ids — the frontend's style
        # gate rejects duplicates, and per-row block collection used to
        # inject every block layer twice (variant rows share config)
        assert len(layers) == len(set(layers)), (
            f"duplicate layer ids: {sorted(x for x in layers if layers.count(x) > 1)}"
        )
        # B2 regression: catalog token == endpoint token (the immutable
        # ?v= URL only works when both compute the same value)
        catalog = Client().get("/v1/map/layers/wd-outdoor-base-ofm-hill")
        assert catalog.status_code == 200
        catalog_version = catalog.json()["style_version"]
        assert catalog_version is not None
        assert catalog_version == response.headers["X-Map-Style-Version"]

        # overlay styles stay un-composed
        overlay = Client().get("/v1/map/styles/transport-stops.json")
        overlay_ids = [layer["id"] for layer in overlay.json()["layers"]]
        assert "wd-basemap-transit-stations" not in overlay_ids

        # the token rotates when a contributing PRESENCE row changes
        before = Client().get("/v1/map/styles/wd-outdoor-base-ofm-hill.json")
        row = MapLayer.objects.filter(slug="transport-stops-presence").first()
        assert row is not None
        row.save(update_fields=["modified"])  # bumps modified
        after = Client().get("/v1/map/styles/wd-outdoor-base-ofm-hill.json")
        assert (
            before.headers["X-Map-Style-Version"]
            != after.headers["X-Map-Style-Version"]
        )

        # …and when the basemap's presence LINK SET changes — a pure
        # M2M unlink touches no row's ``modified`` (live bug: the dev
        # server kept serving a presence-less body after the seed
        # wired the links). Both the token and the BODY must rotate.
        basemap = MapLayer.objects.filter(
            slug="wd-outdoor-base-ofm-hill", profile=MapLayer.Profile.full
        ).first()
        assert basemap is not None
        transport = MapLayer.objects.filter(slug="transport-stops-presence").first()
        assert transport is not None
        basemap.presence_layers.remove(transport)
        unlinked = Client().get("/v1/map/styles/wd-outdoor-base-ofm-hill.json")
        assert (
            unlinked.headers["X-Map-Style-Version"]
            != after.headers["X-Map-Style-Version"]
        )
        unlinked_ids = [layer["id"] for layer in unlinked.json()["layers"]]
        assert "wd-basemap-transit-stations" not in unlinked_ids
        assert "wd-basemap-accommodations-icons" in unlinked_ids
        basemap.presence_layers.add(transport)  # restore for other tests
