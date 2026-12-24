"""Amenity overlay family: importance bands, tile contract, sprites.

The ten non-accommodation amenity overlays are seeded from
``seed_lib.AMENITY_OVERLAYS`` specs, BOUND to the shared ``poi-overlay``
template pair (openspec ``map-style-templates``) — these tests pin the
band matrix (importance-scaled min_zoom / cluster_max_zoom /
max_label_zoom per tier), the geoplaces tile-URL contract per subtree,
the per-subtree sprite fallback, and that every subset twin stays
walker-clean while the full documents keep their (deliberate)
full-profile-only expressions — every contract on the BOUND document
(``_bound``: the template bound with the group's seeded bindings, the
``poi.icon_scale`` multiplier resolved to its default), exactly what a
seeded row serves. Two mechanical changes since the conversion: the
count scale sits at index 3 of a cluster stop value (the multiplier
took index 2), and the seed-entry identity assertions became template
and binding assertions.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest

from django.test import SimpleTestCase

from server.apps.basemaps import binding
from server.apps.basemaps import seed_lib as lib
from server.apps.basemaps.models import MapLayer
from server.apps.basemaps.resolution import resolve_tokens, strip_style_comments
from server.apps.basemaps.validation import StyleValidationError, validate_subset_style


def _bound(subtree: str, profile: str = "full") -> dict[str, Any]:
    """The ``poi-overlay`` template bound for one subtree with its seeded
    bindings — the document the seeded row serves (parameters resolved
    to the seed defaults, editor comments stripped)."""
    spec = lib.AMENITY_OVERLAYS[subtree]
    key = (lib.POI_OVERLAY_TEMPLATE, profile)
    values = binding.effective_values(
        lib.STYLE_TEMPLATE_SCHEMAS[key],
        lib.poi_bindings(subtree, profile),
        binding.builtin_binding_values(subtree, float(spec.min_zoom), None),
    )
    document = binding.bind_style(lib.STYLE_TEMPLATES[key], values)
    return resolve_tokens(strip_style_comments(document), {lib.POI_ICON_SCALE_PARAM: 1})


#: The band matrix (importance-scaled, see the AMENITY_OVERLAYS
#: docstring for the staging counts/averages behind it): (overlay floor,
#: cluster ceiling, label zoom). Since 2026-12-24 the cluster ceiling is
#: the RAW floor − 3 (clusters stand in until the raw icons start, the
#: two-zoom transition graduates nothing — ``importance_threshold=101``).
EXPECTED_BANDS: dict[str, tuple[int, int, int]] = {
    # tier A (avg importance >= 50): accommodation parity
    "restaurant": (5, 11, 11),
    "health_and_emergency": (5, 9, 11),
    "outdoor_services": (5, 10, 11),
    # tier B (~30-50): appear mid-zoom, individual by z12
    "groceries": (9, 11, 11),
    "shopping": (9, 11, 11),
    "tourism": (9, 10, 11),
    "services": (9, 11, 11),
    "finance": (9, 11, 11),
    # tier C (< 30): close-up only (toilets, parking)
    "utilities": (13, 11, 13),
    "automotive": (13, 11, 13),
}

#: The raw icons' floor per subtree (one zoom before the family's
#: passive presence; 14 for every family without one).
EXPECTED_RAW_FLOORS: dict[str, int] = {
    "restaurant": 14,
    "health_and_emergency": 12,
    "outdoor_services": 13,
    "tourism": 13,
}


class AmenityBandTests(SimpleTestCase):
    def test_all_ten_subtrees_present(self) -> None:
        assert set(lib.AMENITY_OVERLAYS) == set(EXPECTED_BANDS)

    def test_bands_match_tiers(self) -> None:
        for subtree, (floor, cmz, label) in EXPECTED_BANDS.items():
            spec = lib.AMENITY_OVERLAYS[subtree]
            assert spec.min_zoom == floor, subtree
            assert spec.cluster_max_zoom == cmz, subtree
            assert spec.max_label_zoom == label, subtree
            # clusters stand in until the raw floor
            assert spec.cluster_max_zoom == spec.raw_min_zoom - 3, subtree
            assert spec.raw_min_zoom == EXPECTED_RAW_FLOORS.get(subtree, 14), subtree

    def test_orders_are_unique(self) -> None:
        orders = [spec.order for spec in lib.AMENITY_OVERLAYS.values()]
        assert len(orders) == len(set(orders))


class AmenityStyleContractTests(SimpleTestCase):
    """One sweep per subtree over the generated full document."""

    def test_tile_url_carries_subtree_filter_and_band_params(self) -> None:
        for subtree, (floor, cmz, label) in EXPECTED_BANDS.items():
            style = _bound(subtree)
            source = style["sources"][f"wd-{subtree}"]
            template: str = source["tiles"][0]
            assert template.split("?", 1)[0].endswith(".mlt"), subtree
            assert f"category_tree={subtree}" in template, subtree
            assert f"cluster_max_zoom={cmz}" in template, subtree
            assert f"max_label_zoom={label}" in template, subtree
            assert "cache_ttl_days=1" in template, subtree
            assert "fields=color,parent_color,parent_slug," in template, subtree

    def test_tile_url_fields_carry_popup_props(self) -> None:
        """Amenity popups render from tile properties: elevation and
        the per-kind icon key (category_identifier) ride the fields
        list (opt-in in the tile function — migration 0077)."""
        for subtree in EXPECTED_BANDS:
            for profile in ("full", "subset"):
                template: str = _bound(subtree, profile)["sources"][f"wd-{subtree}"][
                    "tiles"
                ][0]
                assert "category_identifier" in template, subtree
                assert "elevation" in template, subtree

    def test_source_zooms_match_tier(self) -> None:
        for subtree, (floor, _cmz, _label) in EXPECTED_BANDS.items():
            source = _bound(subtree)["sources"][f"wd-{subtree}"]
            assert source["minzoom"] == floor, subtree
            assert source["maxzoom"] == 14, subtree
            assert source["encoding"] == "mlt", subtree
            assert source["promoteId"] == "slug", subtree

    def test_layer_floors_match_tier(self) -> None:
        for subtree, (floor, _cmz, _label) in EXPECTED_BANDS.items():
            style = _bound(subtree)
            by_id = {layer["id"]: layer for layer in style["layers"]}
            assert by_id[f"wd-{subtree}-clusters"]["minzoom"] == floor, subtree
            # the raw icons start one zoom before the family's presence
            # (owner 2026-12-24: "only show when zoomed in")
            raw_floor = EXPECTED_RAW_FLOORS.get(subtree, 14)
            assert by_id[f"wd-{subtree}"]["minzoom"] == raw_floor, subtree
            assert set(style["metadata"]["wd:slot_layers"]) == set(by_id)

    def test_sprite_is_per_subtree_with_root_fallback(self) -> None:
        """Each overlay loads its OWN sprite id (sprite ids are add-once
        on the frontend — transport lesson) and every icon lookup
        coalesces to the subtree ROOT icon, so markers render even
        where the subtree's leaf icons are missing."""
        for subtree in EXPECTED_BANDS:
            style = _bound(subtree)
            entry = style["sprite"][0]
            assert entry["id"] == f"wd-sdf-{subtree}", subtree
            assert entry["url"].endswith(f"/sdf_sprite/{subtree}"), subtree
            symbol = next(
                layer for layer in style["layers"] if layer["id"] == f"wd-{subtree}"
            )
            fallbacks = _fallbacks(symbol["layout"]["icon-image"])
            assert f"wd-sdf-{subtree}:mono/amenity.{subtree}" in fallbacks, subtree

    def test_label_step_at_max_label_zoom(self) -> None:
        for subtree, (_floor, _cmz, label) in EXPECTED_BANDS.items():
            symbol = next(
                layer
                for layer in _bound(subtree)["layers"]
                if layer["id"] == f"wd-{subtree}"
            )
            assert symbol["paint"]["text-opacity"] == [
                "step",
                ["zoom"],
                0,
                label,
                1,
            ], subtree

    def test_cluster_nodes_are_count_scaled_icons(self) -> None:
        """Cluster nodes render the SAME per-kind icon as individuals,
        scaled by member count (1.1× at 2 → 1.8× at ≥ 12, clamped) —
        no count labels, no bubbles (membership comes from
        /v1/geoplaces/near on click)."""
        for subtree in EXPECTED_BANDS:
            full = _bound(subtree)
            by_id = {layer["id"]: layer for layer in full["layers"]}
            cluster = by_id[f"wd-{subtree}-clusters"]
            assert cluster["type"] == "symbol", subtree
            assert f"wd-{subtree}-cluster-count" not in by_id, subtree
            size = cluster["layout"]["icon-size"]
            # TOP-LEVEL zoom interpolate (the only legal zoom shape —
            # see test_no_zoom_outside_toplevel_interpolate) with
            # per-stop values ["*", base, icon_scale, count-scale] — the
            # icon-size multiplier (resolved to 1) sits at index 2, the
            # count scale moved to index 3 with the conversion
            assert size[0] == "interpolate" and size[2] == ["zoom"], subtree
            stops = [float(stop) for stop in size[3::2]]
            values = size[4::2]
            # stops strictly ascending (MapLibre hard parse error)
            assert stops == sorted(stops) and len(set(stops)) == len(stops), subtree
            for value in values:
                assert value[0] == "*", (subtree, value)
                assert value[2] == 1, (subtree, value)
                count_scale = value[3]
                # count scale: 1 → 1.0 (singles), 2 → 1.1,
                # 12 → 1.8 (MapLibre clamps beyond)
                assert count_scale[2] == ["get", "count"], subtree
                assert count_scale[3::2] == [1, 2, 12], subtree
                assert count_scale[4::2] == [1.0, 1.1, 1.8], subtree

    def test_no_zoom_outside_toplevel_interpolate(self) -> None:
        """MapLibre's expression spec: ["zoom"] may ONLY be the input
        of a TOP-LEVEL step/interpolate — anywhere else the whole
        document is rejected (staging incident 2026-11-06: all eleven
        full-profile POI overlays served "invalid style documents"
        after an icon-size ``["*", zoom-ladder, count-scale]`` product;
        styl's ruleset did not flag it, the frontend validator did).
        This walker enforces the rule on every generated document."""

        def assert_zoom_legal(expr: Any, top: bool, path: str) -> None:
            if not isinstance(expr, list):
                return
            if expr and expr[0] in ("interpolate", "step"):
                if expr[2] == ["zoom"]:  # legal exactly here, at top
                    assert top, f"zoom-interpolate nested at {path}"
                for child in expr[3:]:
                    assert_zoom_legal(child, False, path)
                return
            for child in expr:
                if child == ["zoom"]:
                    msg = f"bare zoom outside top-level input at {path}"
                    assert top, msg
                else:
                    assert_zoom_legal(child, False, path)

        documents = {
            "accommodations": lib.ACCOMMODATIONS_STYLE,
            "accommodations-subset": lib.ACCOMMODATIONS_STYLE_SUBSET,
            **{subtree: _bound(subtree) for subtree in EXPECTED_BANDS},
            **{f"{k}-subset": _bound(k, "subset") for k in EXPECTED_BANDS},
        }
        # LAYOUT only: zoom is legal there exclusively as the input of
        # a TOP-LEVEL step/interpolate (the incident class). PAINT
        # allows broader zoom usage (case-wrapped camera expressions
        # are valid) — the authoritative validator in CI covers paint.
        for name, style in documents.items():
            for layer in style["layers"]:
                for key, expr in (layer.get("layout") or {}).items():
                    assert_zoom_legal(expr, True, f"{name}:{layer['id']}.{key}")

    def test_marker_interaction_contract(self) -> None:
        """Design-review contract (2026-11-07): decluttering sorts
        ASCENDING (importance NEGATED), hover lives in PAINT props only
        (feature-state is illegal in layout like icon-size), the
        selection plate is a white circle with a category ring, and a
        declutter-proof selected-icon twin sits on top."""
        for subtree in EXPECTED_BANDS:
            style = _bound(subtree)
            by_id = {layer["id"]: layer for layer in style["layers"]}
            for layer_id in (f"wd-{subtree}-clusters", f"wd-{subtree}"):
                layer = by_id[layer_id]
                layout = layer["layout"]
                # collision-aware: no forced overlap; importance negated
                # (named places win the ties inside a kind)
                assert "icon-allow-overlap" not in layout, (subtree, layer_id)
                assert layout["symbol-sort-key"] == lib._poi_sort_key(), (
                    subtree,
                    layer_id,
                )
                # hover = halo COLOR change only (owner 2026-11-08):
                # the halo recolors to the category color; NO plate,
                # NO size change, NO opacity change — and a SELECTED
                # feature keeps the default halo (owner 2026-12-18:
                # the selected gate is the first branch, hover second;
                # test_hover_halo_yields_to_selected evaluates it)
                halo_color = layer["paint"]["icon-halo-color"]
                assert halo_color[0] == "case", subtree
                assert halo_color[1] == [
                    "boolean",
                    ["feature-state", "selected"],
                    False,
                ], subtree
                assert halo_color[2] == "#ffffff", subtree
                assert halo_color[3][1] == ["feature-state", "hovered"], subtree
                assert halo_color[4] == [
                    "coalesce",
                    ["get", "color"],
                    "#718096",
                ], subtree
                assert halo_color[5] == "#ffffff", subtree
                # halo WIDTH back to the plain zoom ladder
                assert layer["paint"]["icon-halo-width"][0] == "interpolate"
            # selection plate
            plate = by_id[f"wd-{subtree}-selected"]
            paint = plate["paint"]
            assert paint["circle-color"] == "#ffffff", subtree
            assert paint["circle-blur"] == 0, subtree
            # selected-ONLY: no hover branch (hover must not look
            # active — it lives in the icon halo alone)
            assert paint["circle-opacity"] == [
                "case",
                ["boolean", ["feature-state", "selected"], False],
                1,
                0,
            ], subtree
            assert paint["circle-stroke-color"][0] == "case", subtree
            # the ring storm regression: stroke opacity MUST be gated —
            # it defaults to 1 and renders for EVERY feature regardless
            # of circle-opacity (2026-11-07 staging incident)
            assert paint["circle-stroke-opacity"][0] == "case", subtree
            assert paint["circle-stroke-opacity"] == [
                "case",
                ["boolean", ["feature-state", "selected"], False],
                1,
                0,
            ], subtree
            # radius per-stop values scale by the count factor
            radius = paint["circle-radius"]
            assert radius[2] == ["zoom"], subtree
            assert radius[4][0] == "*", subtree
            # declutter-proof selected icon on top
            sel_icon = by_id[f"wd-{subtree}-selected-icon"]
            assert sel_icon["filter"] == ["==", ["get", "slug"], ""], subtree
            assert sel_icon["layout"]["icon-allow-overlap"] is True, subtree

    def test_selected_icon_twin_matches_its_icon_size(self) -> None:
        """The ``*-selected-icon`` twin is a declutter-proof REDRAW of a
        layer's own icon on its selection plate — it has to draw at the
        icon's size, or the selected place shows a second, differently
        sized copy of its icon (owner report 2026-12-17: the
        accommodations twin rode the CLUSTER ladder — 0.4 against the
        icon's 0.75 at z13, while the plate is cut as 24 × the icon +
        3 px). The accommodations twin is EXPRESSION-identical to its
        icon (its filter matches one place — no count scale); the amenity
        template's twin carries the same zooms, sizes and multiplier and
        may only append the count scale, which is 1.0 at count 1."""
        # accommodations: one ladder (the shared overlay ladder since
        # 2026-12-24) for the icon and its twin, the icon_scale parameter
        # on every stop
        token = lib.ACCOMMODATIONS_ICON_SCALE_TOKEN
        by_id = {layer["id"]: layer for layer in lib.ACCOMMODATIONS_STYLE["layers"]}
        icon = by_id["wd-accommodations"]["layout"]
        twin = by_id["wd-accommodations-selected-icon"]
        assert icon["icon-size"] == [
            "interpolate",
            ["linear"],
            ["zoom"],
            *[
                item
                for zoom, size in lib._AMENITY_ICON_SIZE_STOPS
                for item in (zoom, ["*", size, token])
            ],
        ]
        assert twin["layout"]["icon-size"] == icon["icon-size"]
        # the twin's own contract is untouched by the size fix
        assert twin["filter"] == ["==", ["get", "slug"], ""]
        assert twin["layout"]["icon-allow-overlap"] is True
        assert twin["layout"]["icon-ignore-placement"] is True
        # clusters keep the (smaller) cluster ladder
        clusters = by_id["wd-accommodations-clusters"]["layout"]["icon-size"]
        assert [value[1] for _zoom, value in _stops(clusters)] == [
            size for _zoom, size in lib._AMENITY_ICON_SIZE_STOPS
        ]
        # the subset twin bakes the same individual stops (no token there)
        subset = next(
            layer
            for layer in lib.ACCOMMODATIONS_STYLE_SUBSET["layers"]
            if layer["id"] == "wd-accommodations"
        )
        assert subset["layout"]["icon-size"] == lib._size_ladder(
            lib._AMENITY_ICON_SIZE_STOPS
        )
        # amenity overlays (``poi-overlay`` template, multiplier resolved
        # to its default 1): the twin is the icon's ladder + the count
        # scale on every stop — nothing else
        for subtree in EXPECTED_BANDS:
            by_id = {layer["id"]: layer for layer in _bound(subtree)["layers"]}
            icon_size = by_id[f"wd-{subtree}"]["layout"]["icon-size"]
            twin_size = by_id[f"wd-{subtree}-selected-icon"]["layout"]["icon-size"]
            assert _stops(twin_size) == [
                (zoom, [*value, lib._CLUSTER_COUNT_SCALE])
                for zoom, value in _stops(icon_size)
            ], subtree
            # ... and that scale is the identity for a single place
            assert lib._CLUSTER_COUNT_SCALE[3:5] == [1, 1.0], subtree

    def test_hover_halo_yields_to_selected(self) -> None:
        """Owner 2026-12-18: "sometimes a selected icon changes line
        width or color. This should never happen — only the ring."
        The hover-halo expression of every hover-aware icon layer (the
        accommodations overlay and the ten amenity overlays, raw +
        clusters) puts the ``selected`` gate FIRST: a selected feature
        keeps the default white halo whatever ``hovered`` says — a
        stray hover state (a touch tap, a client that does not keep
        the selected feature un-hovered) must not recolor it; the plate,
        the ring and the selected-icon twin stay the only active
        signals. Hover still recolors an UNSELECTED halo (owner
        2026-11-08), and nothing else about the layer moves."""
        documents = {
            "accommodations": lib.ACCOMMODATIONS_STYLE,
            **{subtree: _bound(subtree) for subtree in EXPECTED_BANDS},
        }
        for name, style in documents.items():
            prefix = "wd-accommodations" if name == "accommodations" else f"wd-{name}"
            for layer_id in (f"{prefix}-clusters", prefix):
                paint = _layer(style, layer_id)["paint"]
                assert paint["icon-halo-color"] == [
                    "case",
                    ["boolean", ["feature-state", "selected"], False],
                    "#ffffff",
                    ["boolean", ["feature-state", "hovered"], False],
                    ["coalesce", ["get", "color"], "#718096"],
                    "#ffffff",
                ], (name, layer_id)
                halo = eval_paint(paint["icon-halo-color"], {"color": "#123456"})
                assert halo(selected=True, hovered=True) == "#ffffff", layer_id
                assert halo(selected=True, hovered=False) == "#ffffff", layer_id
                assert halo(selected=False, hovered=True) == "#123456", layer_id
                assert halo(selected=False, hovered=False) == "#ffffff", layer_id
                # a feature without a category color falls back to the
                # neutral gray on hover — never on selection
                no_color = eval_paint(paint["icon-halo-color"], {})
                assert no_color(selected=False, hovered=True) == "#718096", layer_id
                assert no_color(selected=True, hovered=True) == "#ffffff", layer_id

    def test_accommodations_icons_are_collision_aware_clusters_always_draw(
        self,
    ) -> None:
        """Supersedes the 2026-11-23 "always draw and never claim"
        exemption (owner 2026-12-24: "it should not collide — hide by
        importance"): the raw icons yield to what was placed before them
        and claim their box; the clusters always draw (a cluster stands
        in for every member) and claim too — a passive presence icon or
        a minor basemap label placed after them gives way. The plate
        sits ABOVE the label band through the slot anchor, so the
        city/peak keepers are placed before the overlay and survive."""
        style = lib.ACCOMMODATIONS_STYLE
        by_id = {layer["id"]: layer for layer in style["layers"]}
        raw = by_id["wd-accommodations"]["layout"]
        assert "icon-overlap" not in raw and "icon-allow-overlap" not in raw
        assert "icon-ignore-placement" not in raw
        assert raw["symbol-sort-key"] == lib._poi_sort_key()
        assert raw["icon-padding"] == lib._OVERLAY_ICON_PADDING
        clusters = by_id["wd-accommodations-clusters"]["layout"]
        assert clusters["icon-overlap"] == "always"
        assert "icon-ignore-placement" not in clusters

    def test_subset_sprites_are_regular_packs(self) -> None:
        """Leaflet rasterizes sprite sheets as plain images — SDF packs
        (distance fields) render as noise. The subset twins must
        reference the REGULAR /sprite/<subtree> packs (same icon
        names, incl. the mono/amenity.<subtree> root fallback)."""
        for subtree in EXPECTED_BANDS:
            sub = _bound(subtree, "subset")
            (sprite,) = sub["sprite"]
            assert sprite["id"] == f"wd-{subtree}", subtree
            assert sprite["url"].endswith(f"/sprite/{subtree}"), subtree
            cluster_icon = sub["layers"][0]["layout"]["icon-image"]
            assert cluster_icon == f"wd-{subtree}:mono/amenity.{subtree}", subtree
        acc = lib.ACCOMMODATIONS_STYLE_SUBSET
        (sprite,) = acc["sprite"]
        assert sprite["url"].endswith("/sprite/accommodation")
        raw = next(l for l in acc["layers"] if l["id"] == "wd-accommodations")
        assert raw["layout"]["icon-image"] == (
            "wd-accommodations:mono/amenity.accommodation.unknown"
        )

    def test_subset_cluster_icons_oversize_raw_ladder(self) -> None:
        """Subset twins: static-sprite cluster icons at a strictly
        ascending zoom ladder (count-independent — the whitelist has
        no ``*``)."""
        for subtree in EXPECTED_BANDS:
            subset = _bound(subtree, "subset")
            by_id = {layer["id"]: layer for layer in subset["layers"]}
            cluster = by_id[f"wd-{subtree}-clusters"]
            assert cluster["type"] == "symbol", subtree
            size = cluster["layout"]["icon-size"]
            stops = [float(stop) for stop in size[3::2]]
            assert size[2] == ["zoom"], subtree
            assert stops == sorted(stops) and len(set(stops)) == len(stops), subtree
            raw = by_id[subtree if subtree.startswith("wd-") else f"wd-{subtree}"]
            assert stops[0] > raw["layout"]["icon-size"][4], subtree


def _layer(style: dict[str, Any], layer_id: str) -> dict[str, Any]:
    return next(layer for layer in style["layers"] if layer["id"] == layer_id)


def eval_paint(expression: Any, properties: dict[str, Any]) -> Callable[..., Any]:
    """Evaluate a paint expression for a given feature-state: the few
    operators the halo paints use (``case``, ``boolean``, ``coalesce``,
    ``feature-state``, ``get``) over the feature's ``properties``; any
    other expression comes back as-is (an opaque color expression).
    Returns an ``evaluate(selected=..., hovered=...)`` callable — the
    keyword names are the feature-state keys. Shared with the transport
    contract tests (``test_style_profiles``)."""

    def run(node: Any, state: dict[str, bool]) -> Any:
        if not isinstance(node, list):
            return node
        op, *args = node
        if op == "feature-state":
            return state.get(args[0])
        if op == "get":
            return properties.get(args[0])
        if op == "boolean":
            value = run(args[0], state)
            return bool(value) if value is not None else run(args[1], state)
        if op == "coalesce":
            return next(
                (value for arg in args if (value := run(arg, state)) is not None),
                None,
            )
        if op == "any":
            return any(run(arg, state) for arg in args)
        if op == "in":
            haystack = run(args[1], state)
            return isinstance(haystack, str) and run(args[0], state) in haystack
        if op == "case":
            *pairs, fallback = args
            for condition, value in zip(pairs[::2], pairs[1::2], strict=True):
                if run(condition, state):
                    return run(value, state)
            return run(fallback, state)
        return node

    def evaluate(**state: bool) -> Any:
        return run(expression, state)

    return evaluate


def _stops(ladder: list[Any]) -> list[tuple[Any, Any]]:
    """(zoom, value) stops of a zoom ``interpolate`` ladder."""
    assert ladder[:3] == ["interpolate", ["linear"], ["zoom"]]
    return list(zip(ladder[3::2], ladder[4::2], strict=True))


def _fallbacks(expression: Any) -> set[str]:
    """Static ``image`` literals inside an icon expression tree."""
    found: set[str] = set()
    if isinstance(expression, list):
        if (
            len(expression) == 2
            and expression[0] == "image"
            and isinstance(expression[1], str)
        ):
            found.add(expression[1])
        for child in expression:
            found |= _fallbacks(child)
    return found


class AmenitySubsetProfileTests(SimpleTestCase):
    def test_every_subset_twin_passes_the_walker(self) -> None:
        for subtree in EXPECTED_BANDS:
            validate_subset_style(_bound(subtree, "subset"))

    def test_every_full_document_fails_the_walker(self) -> None:
        """Icon ladder (concat/image/coalesce), count labels (to-string)
        and the feature-state selection circle are full-profile only —
        the twins must stay the subset surface (accommodations
        pattern)."""
        for subtree in EXPECTED_BANDS:
            with pytest.raises(StyleValidationError):
                validate_subset_style(_bound(subtree))


class AmenitySeedEntryTests(SimpleTestCase):
    def test_catalog_entries_exist_for_all_subtrees(self) -> None:
        from server.apps.basemaps.management.commands.map_seed import LAYERS

        by_slug = {entry["slug"]: entry for entry in LAYERS}
        for subtree, spec in lib.AMENITY_OVERLAYS.items():
            entry = by_slug.get(subtree)
            assert entry is not None, subtree
            assert entry["min_zoom"] == spec.min_zoom, subtree
            assert entry["order"] == spec.order, subtree
            # the entry binds the shared template pair with its group's
            # values — no inline document
            assert "style" not in entry, subtree
            assert entry["style_template"] == "poi-overlay", subtree
            assert entry["style_bindings"] == lib.poi_bindings(subtree), subtree
            (variant,) = entry["variants"]
            assert variant["profile"] == "subset", subtree
            assert "style" not in variant, subtree
            assert variant["style_template"] == "poi-overlay", subtree
            assert variant["style_bindings"] == lib.poi_bindings(subtree, "subset"), (
                subtree
            )
            # the shared knob on the full row only
            assert entry["parameters"] == {"poi.icon_scale": None}, subtree
            assert variant["parameters"] == {}, subtree
            assert entry["categories"] == [
                {"slug": subtree, "use": "filter"},
                {"slug": subtree, "use": "legend"},
            ], subtree
            # Server-side clustering — a client hint would double-cluster
            assert "clustering" not in entry["config"], subtree

    def test_overlays_carry_categories_and_no_icon_refs(self) -> None:
        """The menu icon is derived from the layer's category at serve
        time (``icon_url`` in the layers payload) — no overlay definition
        carries an icon-library string any more, and every overlay has at
        least one category link to derive it from."""
        from server.apps.basemaps.management.commands.map_seed import LAYERS

        overlays = [
            entry for entry in LAYERS if entry.get("role") == MapLayer.Role.overlay
        ]
        assert len(overlays) >= 20
        for entry in overlays:
            assert "icon" not in entry, entry["slug"]
            assert entry["categories"], entry["slug"]

    def test_route_and_area_overlays_link_their_overlay_category(self) -> None:
        """The nine route/area overlays have no POI group — they take their
        icon from the ``overlays`` vocabulary (migration categories.0029)
        through a ``primary`` link."""
        from server.apps.basemaps.management.commands.map_seed import LAYERS

        by_slug = {entry["slug"]: entry for entry in LAYERS}
        for slug, category in {
            "ch.swisstopo.swisstlm3d-wanderwege": "hiking_trails",
            "mtb": "mtb",
            "cycling": "cycling",
            "slopes": "ski_slopes",
            "ch.swisstopo-karto.skitouren": "ski_tours",
            "ch.swisstopo.schneeschuhwandern": "snowshoe_tours",
            "ch.swisstopo.hangneigung-ueber_30": "steep_terrain",
            "wildruhe_und_jagdbann": "wildlife_protection",
            "ch.bafu.alpweiden-herdenschutzhunde": "alpine_pastures",
        }.items():
            assert by_slug[slug]["categories"] == [
                {"slug": category, "use": "primary"}
            ], slug

    def test_poi_overlays_carry_category_legends(self) -> None:
        """Every POI overlay seeds a category-driven legend section (the
        huts/accommodations shape): the section binds the subtree GROUP
        category — slugs collide across branches (the stray
        'restaurant' leaf), and the group is the category WITH kind
        children, so the catalog payload carries them and the frontend
        legend renders type symbols (2026-11-07: filters shipped, the
        legend payload was null because the lookup matched roots only
        and the ten subtrees had no LEGENDS entries at all)."""
        from server.apps.basemaps.management.commands.map_seed import LEGENDS

        poi_slugs = ["accommodations", *lib.AMENITY_OVERLAYS]
        for slug in poi_slugs:
            definition = LEGENDS.get(slug)
            assert definition is not None, slug
            (section,) = definition["sections"]
            assert section["type"] == "symbol_mono", slug
            assert section["category"] == (
                slug if slug != "accommodations" else "accommodation"
            ), slug
