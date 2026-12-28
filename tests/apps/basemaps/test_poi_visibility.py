"""POI visibility — zoom floors, importance gates, collision, size, labels.

Owner report 2026-12-24 (phone, Bern z14): "Presence POIs are too early
and it should not collide. Hide by importance. Only show when zoomed in
… Icons smaller. Also review the actual overlay styles. Size and when.
Improve label position." — the pure contracts of the reworked styles:

* every passive presence band has its floor, its zoom × importance gate
  (optionally by kind) and its tier as DATA (:data:`seed_lib.POI_PRESENCE_SPECS`,
  :data:`seed_lib.TRANSPORT_PRESENCE_MODE_FLOORS`), and the bound
  documents carry exactly that;
* every presence and overlay icon layer is collision-aware (no
  ``icon-allow-overlap``/``icon-ignore-placement``), importance-sorted,
  with a zoom-scaled ``icon-padding``;
* icon ladders are authored in CSS pixels (12 → 14 px presence, 20 → 26
  px overlays) and the plates hug them;
* icon and name are ONE symbol (``text-optional``): no separate label
  layer, names from the band's label zoom, four anchors at 0.8 em;
* the POI overlays' raw icons start one zoom before their presence and
  ride the same bands one zoom earlier, clusters standing in below;
* :func:`seed_lib.compose_basemap_style` places the LOW tier below the
  street labels and the HIGH tier at the keeper band, in the explicit
  serve order.

The seeded rows, the served composition and the version rotation live in
``test_poi_presence.py``; the seed ownership in
``test_map_seed_templates.py``.
"""

from __future__ import annotations

import itertools
import json
from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest

from tests.apps.basemaps.test_style_profiles import (
    PRESENCE_HALTS_STACK,
    PRESENCE_LOW_STACK,
    PRESENCE_STACK,
    PRESENCE_TOP_STACK,
)

from server.apps.basemaps import binding
from server.apps.basemaps import seed_lib as lib
from server.apps.basemaps.resolution import strip_style_comments

FIXTURES = Path(__file__).resolve().parents[3] / "server/apps/basemaps/fixtures/styles"

GROUPS = tuple(lib.AMENITY_OVERLAYS)
POI_PRESENCE_TEMPLATE = lib.STYLE_TEMPLATES[(lib.POI_PRESENCE_TEMPLATE, "full")]


def _bound(family: str) -> dict[str, Any]:
    values = binding.effective_values(
        lib.STYLE_TEMPLATE_SCHEMAS[(lib.POI_PRESENCE_TEMPLATE, "full")],
        lib.poi_presence_bindings(family),
        binding.builtin_binding_values(
            f"{family}-presence", float(lib.poi_presence_floor(family)), None
        ),
    )
    return strip_style_comments(binding.bind_style(POI_PRESENCE_TEMPLATE, values))


def _bound_overlay(group: str, profile: str = "full") -> dict[str, Any]:
    spec = lib.AMENITY_OVERLAYS[group]
    values = binding.effective_values(
        lib.STYLE_TEMPLATE_SCHEMAS[(lib.POI_OVERLAY_TEMPLATE, profile)],
        lib.poi_bindings(group, profile),
        binding.builtin_binding_values(group, float(spec.min_zoom), None),
    )
    return strip_style_comments(
        binding.bind_style(
            lib.STYLE_TEMPLATES[(lib.POI_OVERLAY_TEMPLATE, profile)], values
        )
    )


def _icons(document: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """The icon+name symbol layers by id (plates and twins excluded)."""
    return {
        layer["id"]: layer
        for layer in document["layers"]
        if layer["type"] == "symbol" and not layer["id"].endswith("-icon")
    }


def _css_px(stops: list[tuple[int, float]], zoom: int) -> float:
    """The glyph a linear ladder draws at ``zoom``, in CSS px."""
    value = stops[0][1]
    for (z0, s0), (z1, s1) in itertools.pairwise(stops):
        if z0 <= zoom <= z1:
            value = s0 + (s1 - s0) * (zoom - z0) / (z1 - z0)
            break
        if zoom > z1:
            value = s1
    return round(value * lib.POI_SPRITE_GLYPH_PX, 1)


#: Every seed document that carries hover plates (pure — no database):
#: the five presence blocks and the twelve overlays, bound with their
#: seeded values where they are templates.
def _hover_documents() -> dict[str, dict[str, Any]]:
    return {
        "accommodations-presence": lib.accommodations_presence_style(),
        "transport-stops-presence": lib.transport_presence_style(),
        **{
            f"{family}-presence": _bound(family) for family in lib.POI_PRESENCE_FAMILIES
        },
        "accommodations": lib.ACCOMMODATIONS_STYLE,
        "transport-stops": lib.TRANSPORT_STYLE,
        **{group: _bound_overlay(group) for group in GROUPS},
    }


HOVER_DOCUMENTS = sorted(_hover_documents())


def _is_hover_id(layer_id: str) -> bool:
    return layer_id.endswith("-hover") or layer_id.endswith("-hover-detail")


def _icon_layers_of(
    hover_id: str, by_id: dict[str, dict[str, Any]]
) -> list[dict[str, Any]]:
    """The icon layer(s) a hover plate lifts, by the seed's naming:
    a POI presence ``<prefix>[minor-]hover`` lifts
    ``<prefix>[minor-]icons``; the transport presence's bands are their
    own icon layers (``wd-basemap-transit-stations`` — the legacy id
    namespace the frontend claims); an overlay's ``<x>-hover`` lifts
    ``<x>`` — and, where the overlay has one, ``<x>-clusters`` too
    (clusters first). The transport overlay's plates are named after its
    selection plates (``transport-stops-hover``, ``…-hover-detail``) and
    lift its icon bands ``transport-stops-icons(-detail)``."""
    if hover_id.startswith("transport-stops-hover"):
        suffix = "-detail" if hover_id.endswith("-detail") else ""
        return [by_id[f"transport-stops-icons{suffix}"]]
    stem = hover_id.removesuffix("-hover")
    if stem.startswith(lib.presence_layer_prefix("transport-stops")):
        # the transport presence predates the suffix: its icons ARE the
        # band (``wd-basemap-transit-stations`` — a claimed id)
        return [by_id[stem]]
    if stem.startswith("wd-basemap-"):
        return [by_id[f"{stem}-icons"]]
    raw = by_id[stem]
    clusters = by_id.get(f"{stem}-clusters")
    return [raw] if clusters is None else [clusters, raw]


def _matches(filt: Any, zoom: float, **props: Any) -> bool:
    """Whether a filter admits ONE feature at a zoom — evaluated the way
    MapLibre does, for the operators the floors and gates use
    (``all`` / ``any``, the comparisons, ``get``, ``zoom``, ``step``,
    ``match``, ``in``, ``!``, ``has``, ``case``); a filter using anything
    else fails the test instead of being guessed at. The LAYER's own
    ``minzoom`` is not part of it (MapLibre never queries a layer outside
    its zoom range)."""

    def run(node: Any) -> Any:
        if not isinstance(node, list):
            return node
        op, *args = node
        if op == "zoom":
            return zoom
        if op == "get":
            return props.get(args[0])
        if op == "all":
            return all(run(arg) for arg in args)
        if op == "any":
            return any(run(arg) for arg in args)
        if op == "!":
            return not run(args[0])
        if op == "has":
            return args[0] in props
        if op == "in":
            needle, haystack = run(args[0]), run(args[1])
            return isinstance(haystack, str) and needle in haystack
        if op == "length":
            return len(run(args[0]))
        if op == "coalesce":
            return next(
                (value for arg in args if (value := run(arg)) is not None), None
            )
        if op == "case":
            *pairs, fallback = args
            for condition, value in zip(pairs[::2], pairs[1::2], strict=True):
                if run(condition):
                    return run(value)
            return run(fallback)
        if op == "step":
            value = run(args[0])
            result = args[1]  # the output below the first stop
            for stop_zoom, output in zip(args[2::2], args[3::2], strict=False):
                if value >= stop_zoom:
                    result = output
            return result
        if op == "match":
            value = run(args[0])
            labels, outputs = args[1], args[2:]
            return run(outputs[0]) if value in labels else run(outputs[-1])
        if op in ("==", "!=", ">", ">=", "<", "<="):
            left, right = run(args[0]), run(args[1])
            return {
                "==": left == right,
                "!=": left != right,
                ">": left > right,
                ">=": left >= right,
                "<": left < right,
                "<=": left <= right,
            }[op]
        raise AssertionError(f"the filter evaluator does not know {op!r}")

    return bool(run(filt))


class TestPresenceSpecs:
    """The per-family data (advisor 2026-12-24) and the bound documents."""

    def test_floors_gates_and_tiers_are_data(self) -> None:
        health, outdoor, restaurant = (
            lib.POI_PRESENCE_SPECS[name] for name in lib.POI_PRESENCE_FAMILIES[:3]
        )
        # owner decision 2026-12-27 ("most or even all should have a
        # presence layer"): tier A first, then the seven low-tier families
        # by rule (test_low_tier_families_follow_the_overlay_band_rule)
        assert lib.POI_PRESENCE_FAMILIES == (
            "health_and_emergency",
            "outdoor_services",
            "restaurant",
            *lib.POI_LOW_TIER_FAMILIES,
        )
        # health: facilities above the street labels from z13, practices
        # and pharmacies below them from z15 — the same importance bands
        assert health.primary.placement == lib.PLACEMENT_KEEPER_BAND
        # hospitals and clinics are named from z16, police, fire stations and
        # mountain rescue from z17 (owner list, round 3)
        assert (health.primary.min_zoom, health.primary.label_min_zoom) == (13, 17)
        assert health.primary.label_early_zoom == 16
        assert health.primary.label_early_kinds == (
            "health_and_emergency.hospital",
            "health_and_emergency.clinic",
        )
        assert health.primary.gate == ((13, 65), (15, 60), (16, 45), (17, 0))
        assert health.minor is not None and health.minor.placement == (
            lib.PLACEMENT_STREET_LABELS
        )
        assert (health.minor.min_zoom, health.minor.label_min_zoom) == (15, 17)
        assert set(health.primary.kinds or ()) == {
            "health_and_emergency.hospital",
            "health_and_emergency.clinic",
            "health_and_emergency.mountain_rescue",
            "health_and_emergency.police",
            "health_and_emergency.fire_station",
        }
        assert health.minor.exclude_kinds == health.primary.kinds
        # outdoor: everything but the bike docks from z14 (above), the
        # docks from z16 (below, unnamed)
        # no presence names (z18 at the earliest)
        assert (outdoor.primary.min_zoom, outdoor.primary.label_min_zoom) == (14, 18)
        # advisor 2026-12-27 (Bern z15 density): the z15 bar 70 → 75
        assert outdoor.primary.gate == ((14, 75), (15, 75), (16, 0))
        assert outdoor.primary.exclude_kinds == (lib.BIKE_RENTAL_KIND,)
        assert outdoor.minor is not None
        assert (outdoor.minor.min_zoom, outdoor.minor.gate, outdoor.minor.kinds) == (
            16,
            None,
            (lib.BIKE_RENTAL_KIND,),
        )
        # restaurant: the low tier, z15, never named
        assert restaurant.minor is None
        assert restaurant.primary.placement == lib.PLACEMENT_STREET_LABELS
        assert (restaurant.primary.min_zoom, restaurant.primary.label_min_zoom) == (
            15,
            lib.NO_LABEL_ZOOM,
        )
        # advisor 2026-12-27 (Bern z15 density): 60/48 → 65/50
        assert restaurant.primary.gate == ((15, 65), (16, 50), (17, 0))

    def test_low_tier_families_follow_the_overlay_band_rule(self) -> None:
        """Owner decision 2026-12-27: "Most or even all should have a
        presence layer. No conflicts." The low-tier families (food,
        retail, services) follow a rule: the overlay's band ONE zoom later
        (the overlay shows one zoom earlier than its presence, as for tier
        A), everything raw at z16 at the latest, never named, BELOW the
        street labels, carried by the MINOR band — the main band is empty,
        so nothing of them competes with transit, health or
        accommodations. The tiles are the overlay's (toggling the overlay
        reuses them)."""
        assert lib.POI_LOW_TIER_FAMILIES == (
            "groceries",
            "shopping",
            "tourism",
            "services",
            "finance",
            "utilities",
            "automotive",
        )
        # family: (presence icon floor, presence gate) — groceries,
        # shopping, services and finance start at z14 with the overlay's
        # graduation bar (advisor 2026-12-27, Bern z15 density), tourism
        # and the two z13 overlays one zoom after their overlay
        expected = {
            "groceries": (14, ((14, 60), (15, 50), (16, 0))),
            "shopping": (14, ((14, 60), (15, 50), (16, 0))),
            "tourism": (12, ((12, 70), (13, 60), (14, 50), (16, 0))),
            "services": (14, ((14, 60), (15, 50), (16, 0))),
            "finance": (14, ((14, 60), (15, 50), (16, 0))),
            "utilities": (14, ((14, 60), (15, 50), (16, 0))),
            "automotive": (14, ((14, 60), (15, 50), (16, 0))),
        }
        assert lib.POI_LOW_TIER_PRESENCE_SHIFT == {
            "groceries": 2,
            "shopping": 2,
            "tourism": 1,
            "services": 2,
            "finance": 2,
            "utilities": 1,
            "automotive": 1,
        }
        for family, (floor, gate) in expected.items():
            spec = lib.POI_PRESENCE_SPECS[family]
            overlay = lib.AMENITY_OVERLAYS[family]
            shift = lib.POI_LOW_TIER_PRESENCE_SHIFT[family]
            assert spec.minor is not None, family
            # the overlay's raw floor one or two zooms later, its ladder too
            assert spec.minor.min_zoom == overlay.raw_min_zoom + shift == floor, family
            assert spec.minor.gate == gate, family
            assert gate == lib._one_zoom_later(
                overlay.gate, lib.PRESENCE_ALL_RAW_CAP, shift
            )
            # all raw no later than the cap
            assert gate[-1][1] == 0 and gate[-1][0] <= lib.PRESENCE_ALL_RAW_CAP
            assert spec.minor.placement == lib.PLACEMENT_STREET_LABELS
            assert spec.minor.kinds is None and spec.minor.exclude_kinds is None
            assert spec.minor.label_min_zoom == lib.NO_LABEL_ZOOM  # never named
            # the main band is empty: never reached, matches nothing
            assert spec.primary.match_nothing
            assert spec.primary.filter() == ["==", ["get", "count"], -1]
            assert spec.primary.min_zoom == lib.NEVER_ZOOM
            # derived, never typed: the table IS the rule
            assert spec == lib.low_tier_presence(overlay), family
        for family, (floor, _gate) in expected.items():
            document = _bound(family)
            layers = {layer["id"]: layer for layer in document["layers"]}
            prefix = f"wd-basemap-{family}-"
            icons = layers[f"{prefix}minor-icons"]
            minor = lib.POI_PRESENCE_SPECS[family].minor
            assert minor is not None
            assert icons["minzoom"] == floor, family
            assert icons["filter"] == minor.filter()
            assert icons["metadata"] == {"wd:placement": "street-labels"}
            # never named: no text at all on the band
            assert "text-field" not in icons["layout"]
            assert layers[f"{prefix}icons"]["minzoom"] == lib.NEVER_ZOOM
            assert layers[f"{prefix}icons"]["filter"] == ["==", ["get", "count"], -1]
            # the tile URL is the overlay's
            tile = document["sources"][f"wd-basemap-{family}"]["tiles"][0]
            assert tile == _bound_overlay(family)["sources"][f"wd-{family}"]["tiles"][0]
        # the cross-family priority: tier A first, the seven after it in
        # the overlays' catalog order (all below the street labels)
        # tourism leads the low tier (advisor 2026-12-27: major sights beat
        # shops), then the overlays' catalog order
        assert lib.PRESENCE_SERVE_ORDER == (
            "transport-stops-presence",
            "health_and_emergency-presence",
            "accommodations-presence",
            "outdoor_services-presence",
            "restaurant-presence",
            "tourism-presence",
            *(
                f"{family}-presence"
                for family in lib.POI_LOW_TIER_FAMILIES
                if family != "tourism"
            ),
        )

    @pytest.mark.parametrize("family", lib.POI_PRESENCE_FAMILIES)
    def test_bound_document_carries_the_spec(self, family: str) -> None:
        spec = lib.POI_PRESENCE_SPECS[family]
        document = _bound(family)
        layers = {layer["id"]: layer for layer in document["layers"]}
        prefix = f"wd-basemap-{family}-"
        assert [layer["id"] for layer in document["layers"]] == [
            f"{prefix}hover",
            f"{prefix}selected",
            f"{prefix}selected-icon",
            f"{prefix}icons",
            f"{prefix}minor-hover",
            f"{prefix}minor-selected",
            f"{prefix}minor-selected-icon",
            f"{prefix}minor-icons",
        ]
        icons = layers[f"{prefix}icons"]
        assert icons["minzoom"] == spec.primary.min_zoom
        assert icons["filter"] == spec.primary.filter()
        assert icons["metadata"] == {"wd:placement": spec.primary.placement}
        # the layers carry the floor; a source floor above its maxzoom 14
        # would be a spec violation (styl E013)
        assert "minzoom" not in document["sources"][f"wd-basemap-{family}"]
        minor = layers[f"{prefix}minor-icons"]
        if spec.minor is None:
            assert minor["minzoom"] == lib.NEVER_ZOOM
            assert minor["filter"] == lib.MATCHES_NOTHING
        else:
            assert minor["minzoom"] == spec.minor.min_zoom
            assert minor["filter"] == spec.minor.filter()
            assert minor["metadata"] == {"wd:placement": spec.minor.placement}
        # the selection plate and its twin carry NO floor (owner
        # 2026-12-24: a place picked below its band's floor or gate still
        # shows its ring + icon; both are opacity-gated on feature-state,
        # and the frontend claims neither as a tap target). The HOVER
        # plate is the exception — a tap target, it takes its icons'
        # floor and filter (TestHoverPlates)
        for stem in ("selected", "selected-icon"):
            assert "minzoom" not in layers[f"{prefix}{stem}"], stem
        for suffix in ("", "minor-"):
            assert (
                layers[f"{prefix}{suffix}hover"]["minzoom"]
                == layers[f"{prefix}{suffix}icons"]["minzoom"]
            ), suffix
        # no separate label layer any more — the name rides the icon
        assert not any(layer["id"].endswith("-labels") for layer in document["layers"])

    def test_importance_gate_expression(self) -> None:
        """``importance >= step(zoom, …)``: the stop's default is the first
        threshold (the layer floor keeps nothing out earlier) and the
        last stop is 0 — everything raw (floored view zoom)."""
        assert lib.importance_gate(((15, 60), (16, 48), (17, 0))) == [
            ">=",
            ["get", "importance"],
            ["step", ["zoom"], 60, 15, 60, 16, 48, 17, 0],
        ]
        health = _icons(_bound("health_and_emergency"))
        assert health["wd-basemap-health_and_emergency-icons"]["filter"] == [
            "all",
            ["==", ["get", "count"], 1],
            [
                "match",
                ["get", "category_identifier"],
                list(
                    lib.POI_PRESENCE_SPECS["health_and_emergency"].primary.kinds or ()
                ),
                True,
                False,
            ],
            [
                ">=",
                ["get", "importance"],
                ["step", ["zoom"], 65, 13, 65, 15, 60, 16, 45, 17, 0],
            ],
        ]
        restaurant = _icons(_bound("restaurant"))["wd-basemap-restaurant-icons"]
        assert restaurant["filter"] == [
            "all",
            ["==", ["get", "count"], 1],
            True,
            [
                ">=",
                ["get", "importance"],
                ["step", ["zoom"], 65, 15, 65, 16, 50, 17, 0],
            ],
        ]
        docks = _icons(_bound("outdoor_services"))[
            "wd-basemap-outdoor_services-minor-icons"
        ]
        assert docks["filter"] == [
            "all",
            ["==", ["get", "count"], 1],
            [
                "match",
                ["get", "category_identifier"],
                [lib.BIKE_RENTAL_KIND],
                True,
                False,
            ],
        ]

    def test_tile_url_mirrors_the_overlay(self) -> None:
        """One URL for overlay and presence (design D5): the bindings carry
        the overlay's cluster ceiling and its graduation threshold."""
        for family in lib.POI_PRESENCE_FAMILIES:
            values = lib.poi_presence_bindings(family)
            for key in lib.POI_TILE_BINDING_KEYS:
                assert values[key] == lib.POI_BINDINGS[family][key], (family, key)
            assert values["tile_extra_params"] == (
                f"&importance_threshold={lib.AMENITY_OVERLAYS[family].graduation}"
            )
            assert lib.tile_extra_params_problem(values["tile_extra_params"]) is None


class TestCollision:
    def test_presence_icons_yield_and_claim(self) -> None:
        """Priority-based, collision-free presence (owner 2026-12-27, kept
        after discussing the alternatives with the advisor): every passive
        presence icon yields to what was placed before it and claims its
        box — ``symbol-sort-key`` puts the most important first, the
        basemap's labels are keepers. No layer forces its icon."""
        documents = [_bound(family) for family in lib.POI_PRESENCE_FAMILIES]
        documents += [
            lib.accommodations_presence_style(),
            lib.transport_presence_style(),
        ]
        for document in documents:
            for layer_id, icons in _icons(document).items():
                layout = icons["layout"]
                assert "icon-ignore-placement" not in layout, layer_id
                assert "icon-overlap" not in layout, layer_id
                assert layout["symbol-sort-key"], layer_id
                # no layer forces its icon (rail/metro included: two
                # records of one station must not both draw)
                assert "icon-allow-overlap" not in layout, layer_id
                if layer_id in (
                    "wd-basemap-transit-stations",
                    "wd-basemap-transit-stations-halts",
                ):
                    # the rail/metro layers claim a slightly wider box; the
                    # route-rich ones ride the ``top`` tier, the plain
                    # halts the one just below the overlays' slot
                    assert layout["icon-padding"] == 3
                    assert icons["metadata"] == {
                        "wd:placement": (
                            lib.PLACEMENT_TOP
                            if layer_id == "wd-basemap-transit-stations"
                            else lib.PLACEMENT_BELOW_OVERLAYS
                        )
                    }
                    continue
                assert layout["icon-padding"] == lib._PRESENCE_ICON_PADDING, layer_id

    def test_sort_key_negates_importance_and_names_win_ties(self) -> None:
        assert lib._poi_sort_key() == [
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

        # ascending: a named 60 sorts before an unnamed 60 and after a 65
        def key(importance: int, name: str) -> int:
            return -(importance * 10 + (5 if name else 0))

        assert key(65, "") < key(60, "Insel") < key(60, "")

    def test_icon_padding_is_zoom_scaled(self) -> None:
        """Advisor 2026-12-27 (priority-based strategy): 6 px at z12–14,
        5 at z15, 3 at z16, 2 at z17+; the rail/metro bands keep 3."""
        assert lib._PRESENCE_ICON_PADDING == [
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

    def test_transit_priority_is_the_mode(self) -> None:
        outer = lib._transport_presence_sort_key()
        # the mode rank minus a route-richness bonus below one rank: of
        # two touching records of one station the interchange wins
        assert outer[0] == "-"
        key, richness = outer[1], outer[2]
        assert key[0] == "case" and key[-1] == len(lib.TRANSPORT_MODES)
        # rail first, bus last
        assert key[1] == ["any", *lib._route_type_conditions(2, subset=True)]
        assert key[2] == 0
        assert richness[0] == "*" and richness[1][2] * richness[2] <= 0.5

    def test_twin_paints_transparent_with_an_empty_id(self) -> None:
        """The anonymous single-place clusters below a family's raw floor
        carry ``slug: ''`` — the rest filter (and the one the frontend
        restores) lets them through, so the twin must not show them."""
        for document in (
            _bound("restaurant"),
            _bound_overlay("restaurant"),
            lib.accommodations_presence_style(),
            lib.ACCOMMODATIONS_STYLE,
            lib.transport_presence_style(),
            lib.TRANSPORT_STYLE,
        ):
            twins = {
                layer["id"]: layer
                for layer in document["layers"]
                if layer["id"].endswith("-icon")
            }
            entries = document["metadata"][lib.SELECTED_TWINS_METADATA_KEY]
            assert {entry["twin"] for entry in entries} == set(twins), document.get(
                "name"
            )
            for entry in entries:
                twin = twins[entry["twin"]]
                assert twin["paint"]["icon-opacity"] == [
                    "case",
                    ["==", ["get", entry["id"]], ""],
                    0,
                    1,
                ], twin["id"]
                assert "text-field" not in twin["layout"], twin["id"]


class TestTransitSizes:
    """Owner 2026-12-24 (phone preview, twice): "presence transport icons
    are too small" — rail/metro 15 → 17 px, the other station modes 14 →
    16 px, bus stops 12 → 13 px."""

    def _layers(self) -> dict[str, dict[str, Any]]:
        return {
            layer["id"]: layer for layer in lib.transport_presence_style()["layers"]
        }

    def test_station_glyphs_by_layer(self) -> None:
        layers = self._layers()
        main = lib._TRANSIT_MAIN_ICON_SIZE_STOPS
        other = lib._TRANSIT_OTHER_ICON_SIZE_STOPS
        assert layers["wd-basemap-transit-stations"]["layout"][
            "icon-size"
        ] == lib._size_ladder(main)
        assert layers["wd-basemap-transit-stations-other"]["layout"][
            "icon-size"
        ] == lib._size_ladder(other)
        assert [_css_px(main, z) for z in (12, 15, 16, 19)] == [15.0, 17.0, 17.0, 17.0]
        assert [_css_px(other, z) for z in (12, 14, 16, 19)] == [14.0, 15.0, 16.0, 16.0]

    def test_twins_and_plates_follow_their_icons(self) -> None:
        layers = self._layers()
        for stem, stops in (
            ("wd-basemap-transit-stations", lib._TRANSIT_MAIN_ICON_SIZE_STOPS),
            ("wd-basemap-transit-stations-other", lib._TRANSIT_OTHER_ICON_SIZE_STOPS),
        ):
            twin = layers[f"{stem}-selected-icon"]
            assert twin["layout"]["icon-size"] == layers[stem]["layout"]["icon-size"]
            radius = layers[f"{stem}-selected"]["paint"]["circle-radius"]
            # half the glyph + 3 px
            assert tuple(radius[3:]) == lib._glyph_plate_radius(stops)

    def test_bus_stops_ladder(self) -> None:
        layers = self._layers()
        stops = lib._TRANSIT_STOPS_ICON_SIZE_STOPS
        assert layers["wd-basemap-transit-stops"]["layout"][
            "icon-size"
        ] == lib._size_ladder(stops)
        assert [_css_px(stops, z) for z in (16, 17, 19)] == [12.0, 13.0, 13.0]
        for suffix in ("selected", "hover"):
            assert layers[f"wd-basemap-transit-stops-{suffix}"]["paint"][
                "circle-radius"
            ] == ["interpolate", ["linear"], ["zoom"], *lib._glyph_plate_radius(stops)]


class TestSizes:
    def test_presence_glyph_is_10_to_12_css_px(self) -> None:
        ladder = lib._PRESENCE_ICON_SIZE_STOPS
        assert [_css_px(ladder, zoom) for zoom in (12, 14)] == [10.0, 10.5]
        assert [_css_px(ladder, zoom) for zoom in (16, 17, 19)] == [11.0, 12.0, 12.0]
        for document in (
            *(_bound(family) for family in lib.POI_PRESENCE_FAMILIES),
            lib.accommodations_presence_style(),
        ):
            for layer in document["layers"]:
                if layer["type"] == "symbol":
                    assert layer["layout"]["icon-size"] == lib._size_ladder(ladder)
        # transit rides its own ladders (TestTransitSizes)

    def test_overlay_glyph_is_20_to_26_css_px(self) -> None:
        ladder = lib._AMENITY_ICON_SIZE_STOPS
        assert [_css_px(ladder, zoom) for zoom in (14, 15, 17, 20)] == [
            20.0,
            24.0,
            26.0,
            28.0,
        ]
        assert lib._ACCOMMODATIONS_ICON_SIZE_STOPS == ladder
        document = _bound_overlay("restaurant")
        raw = document["layers"][-1]
        assert raw["id"] == "wd-restaurant"
        # the multiplier rides every stop
        assert raw["layout"]["icon-size"][4] == ["*", 0.174, lib.POI_ICON_SCALE_TOKEN]

    def test_plates_hug_their_icons(self) -> None:
        assert lib._presence_plate_radius() == (12, 7.99, 16, 8.5, 17, 9.0)
        presence = {layer["id"]: layer for layer in _bound("restaurant")["layers"]}
        for suffix in ("selected", "hover"):
            plate = presence[f"wd-basemap-restaurant-{suffix}"]
            assert plate["paint"]["circle-radius"][-2:] == [17, 9.0]
        overlay = {
            layer["id"]: layer for layer in _bound_overlay("restaurant")["layers"]
        }
        radii = {
            suffix: overlay[f"wd-restaurant-{suffix}"]["paint"]["circle-radius"]
            for suffix in ("selected", "hover")
        }
        assert radii["selected"] == radii["hover"]
        radius = radii["selected"]
        first = 3 + 2 * radius[3::2].index(14)
        assert radius[first : first + 4] == [
            14,
            ["*", 13.01, lib._CLUSTER_COUNT_SCALE],
            15,
            ["*", 15.01, lib._CLUSTER_COUNT_SCALE],
        ]

    def test_variants_are_one_edit(self) -> None:
        assert lib.ICON_SIZE_VARIANT == "default"
        default = lib._css_ladder(lib._PRESENCE_ICON_CSS["default"])
        assert [_css_px(default, zoom) for zoom in (12, 16, 17)] == [10.0, 11.0, 12.0]
        large = lib._css_ladder(lib._PRESENCE_ICON_CSS["large"])
        assert [_css_px(large, zoom) for zoom in (12, 16, 17)] == [12.0, 13.0, 14.0]
        compact = lib._css_ladder(lib._OVERLAY_ICON_CSS["compact"])
        assert [_css_px(compact, zoom) for zoom in (14, 17)] == [18.0, 22.0]


class TestHoverPlates:
    """Owner 2026-12-25 (preview, Brig z12.78): "I can click stuff which
    is not visible" — a tap on empty map opened "Brig, Weri", a bus stop
    whose presence icons start at z16. The hover plates were built like
    the selection plates: floor-less, ungated, opacity 0 at rest. But a
    ``-selected`` plate or twin is never claimed as a tap target by the
    frontend, while every ``*-hover`` is claimed beside its icon layer —
    and ``queryRenderedFeatures`` answers with an opacity-0 circle's
    geometry at every zoom. Hover can only happen on a rendered icon, so
    a hover plate exists exactly where its icon does: its icon layer's
    ``minzoom`` and ``filter`` (the zoom × importance gate and the
    kind/mode conditions included). The selection plates and twins stay
    floor-less and ungated (a place picked from the chooser shows its
    ring at any zoom).
    """

    @pytest.mark.parametrize("name", HOVER_DOCUMENTS)
    def test_every_hover_plate_exists_exactly_where_its_icons_do(
        self, name: str
    ) -> None:
        """Every ``*-hover`` of every seed document: the icon layer's
        zoom range and filter — one icon layer verbatim; an overlay's
        two (clusters + gated raw icons) joined so the plate exists where
        either draws and nowhere else."""
        document = _hover_documents()[name]
        by_id = {layer["id"]: layer for layer in document["layers"]}
        hovers = [layer for layer in document["layers"] if _is_hover_id(layer["id"])]
        assert hovers, name
        for hover in hovers:
            icons = _icon_layers_of(hover["id"], by_id)
            raw = icons[-1]
            assert hover["type"] == "circle", (name, hover["id"])
            assert hover["source"] == raw["source"], (name, hover["id"])
            assert hover["source-layer"] == raw["source-layer"], (name, hover["id"])
            if len(icons) == 1:
                # a presence band, a transport overlay band: verbatim
                assert hover["minzoom"] == raw["minzoom"], (name, hover["id"])
                assert hover.get("maxzoom") == raw.get("maxzoom"), (name, hover["id"])
                assert hover["filter"] == raw["filter"], (name, hover["id"])
                continue
            clusters, raw = icons
            # an overlay: from the clusters' floor (the overlay's own), a
            # cluster OR a raw place from the raw floor through the gate
            assert hover["minzoom"] == clusters["minzoom"], (name, hover["id"])
            assert clusters["minzoom"] <= raw["minzoom"], (name, hover["id"])
            assert hover["filter"] == [
                "any",
                clusters["filter"],
                ["all", [">=", ["zoom"], raw["minzoom"]], raw["filter"]],
            ], (name, hover["id"])

    def test_the_owner_case_a_z16_bus_stop_has_no_plate_at_z12(self) -> None:
        """The owner's "Brig, Weri" is a standalone bus stop: no hover
        plate before the floor its icons draw from — the plate the tap hit
        at z12.78 no longer exists there. Its SELECTION plate stays
        floor-less (the picked-place contract, untouched)."""
        layers = {
            layer["id"]: layer for layer in lib.transport_presence_style()["layers"]
        }
        stops = layers["wd-basemap-transit-stops"]
        hover = layers["wd-basemap-transit-stops-hover"]
        assert stops["minzoom"] == lib.TRANSPORT_PRESENCE_STOP_FLOOR == 16
        assert hover["minzoom"] == stops["minzoom"]
        assert hover["filter"] == stops["filter"]
        weri = {"location_type": 0, "stop_name": "Brig, Weri"}
        assert _matches(hover["filter"], 12.78, **weri)  # the filter alone…
        assert hover["minzoom"] > 12.78  # …the floor keeps the layer out
        assert "minzoom" not in layers["wd-basemap-transit-stops-selected"]
        assert layers["wd-basemap-transit-stops-selected"]["filter"] == hover["filter"]

    def test_transit_hover_plates_carry_the_mode_floors_the_plates_drop(
        self,
    ) -> None:
        """The stations' icon filters band by mode (rail/metro and the
        lifts z12, ferry z13, every other station z15) — the hover plates
        carry those bands, the selection plates the same filter WITHOUT
        them (a picked station shows its ring below its floor)."""
        layers = {
            layer["id"]: layer for layer in lib.transport_presence_style()["layers"]
        }
        for band, floor in (
            ("stations", 13),
            ("stations-halts", 12),
            ("stations-other", 12),
        ):
            hover = layers[f"wd-basemap-transit-{band}-hover"]
            icons = layers[f"wd-basemap-transit-{band}"]
            plate = layers[f"wd-basemap-transit-{band}-selected"]
            assert hover["minzoom"] == icons["minzoom"] == floor, band
            assert hover["filter"] == icons["filter"], band
            assert hover["filter"] != plate["filter"], band
            assert "minzoom" not in plate, band
        home = {
            "location_type": 1,
            "adm0_iso": lib.TRANSPORT_PRESENCE_HOME_COUNTRY,
            "feed_onestop_id": lib.TRANSPORT_PRESENCE_HOME_FEED,
        }
        other = layers["wd-basemap-transit-stations-other-hover"]["filter"]
        # z15 means REAL bus stations (two routes or more); a single-route
        # bus "station" waits for z16 (advisor 2026-12-27)
        real_bus = {**home, "route_types_basic": '"[3]"', "route_onestop_ids": "r" * 40}
        minor_bus = {
            **home,
            "route_types_basic": '"[3]"',
            "route_onestop_ids": "r" * 14,
        }
        assert not _matches(other, 14, **real_bus)
        assert _matches(other, lib.TRANSPORT_PRESENCE_BUS_FLOOR, **real_bus)
        assert not _matches(other, 15, **minor_bus)
        assert _matches(other, 16, **minor_bus)
        # the main layer's hover lifts the ROUTE-RICH rail/metro stations
        # only; the plain halts have their own hover in their own tier
        rail = {**home, "route_types_basic": '"[2]"', "route_onestop_ids": "r" * 200}
        halt = {**home, "route_types_basic": '"[2]"', "route_onestop_ids": "r" * 14}
        main = layers["wd-basemap-transit-stations-hover"]
        halts = layers["wd-basemap-transit-stations-halts-hover"]
        # the MAIN station: on top from z13, in the halts band at z12
        assert not _matches(main["filter"], 12, **rail)
        assert _matches(main["filter"], 13, **rail)
        assert not _matches(main["filter"], 16, **halt)
        assert not _matches(main["filter"], 16, **real_bus)
        assert _matches(halts["filter"], 12, **halt)
        assert _matches(halts["filter"], 12, **rail)  # a main station at z12
        assert not _matches(halts["filter"], 13, **rail)
        assert not _matches(halts["filter"], 16, **rail)
        assert halts["metadata"] == {"wd:placement": lib.PLACEMENT_BELOW_OVERLAYS}
        # …and nothing of a foreign feed's copy of a Swiss station
        foreign = {**rail, "feed_onestop_id": "f-u-nl"}
        assert not _matches(main["filter"], 16, **foreign)

    @pytest.mark.parametrize("group", GROUPS)
    def test_an_overlays_hover_plate_lifts_only_what_the_overlay_draws(
        self, group: str
    ) -> None:
        """Clusters from the overlay's floor; a raw place only from the
        raw floor AND through the zoom × importance gate. Below the raw
        floor the tile function clusters everything and a one-place grid
        cell is an anonymous ``count: 1`` feature NEITHER icon layer draws
        — however important — so the raw branch is bounded by the floor,
        not by the gate alone."""
        spec = lib.AMENITY_OVERLAYS[group]
        by_id = {layer["id"]: layer for layer in _bound_overlay(group)["layers"]}
        hover = by_id[f"wd-{group}-hover"]
        filt = hover["filter"]
        assert hover["minzoom"] == spec.min_zoom
        for zoom in (spec.min_zoom, spec.raw_min_zoom, spec.raw_min_zoom + 2):
            # a cluster stands in for every member, whatever its importance
            assert _matches(filt, zoom, count=2, importance=0, slug=""), (
                group,
                zoom,
            )
        below = spec.raw_min_zoom - 1
        assert not _matches(filt, below, count=1, importance=100, slug=""), group
        assert not _matches(filt, below, count=1, importance=100, slug="a-place"), group
        for zoom, threshold in spec.gate:
            assert _matches(filt, zoom, count=1, importance=threshold), (
                group,
                zoom,
            )
            if threshold > 0:
                assert not _matches(filt, zoom, count=1, importance=threshold - 1), (
                    group,
                    zoom,
                )

    def test_presence_hover_plates_lift_only_what_the_band_draws(self) -> None:
        """The band's gate and its kinds travel into the hover plate:
        a restaurant one point under the bar is no hover target, nor is
        a cluster (no place to open), nor a kind of the other band."""
        restaurant = _bound("restaurant")["layers"][0]
        assert restaurant["id"] == "wd-basemap-restaurant-hover"
        assert restaurant["minzoom"] == 15
        assert not _matches(restaurant["filter"], 15, count=1, importance=64)
        assert _matches(restaurant["filter"], 15, count=1, importance=65)
        assert not _matches(restaurant["filter"], 16, count=1, importance=49)
        assert _matches(restaurant["filter"], 16, count=1, importance=50)
        assert _matches(restaurant["filter"], 17, count=1, importance=0)
        assert not _matches(restaurant["filter"], 17, count=3, importance=100)
        health = _bound("health_and_emergency")["layers"][0]
        assert health["id"] == "wd-basemap-health_and_emergency-hover"
        hospital = {
            "count": 1,
            "importance": 65,
            "category_identifier": "health_and_emergency.hospital",
        }
        assert _matches(health["filter"], 13, **hospital)
        assert not _matches(
            health["filter"],
            13,
            **{**hospital, "category_identifier": "health_and_emergency.pharmacy"},
        )
        assert not _matches(health["filter"], 13, **{**hospital, "importance": 64})

    def test_the_type_filter_lists_every_hover_plate_of_the_layers_it_filters(
        self,
    ) -> None:
        """The catalog's type filter REPLACES the filters of the layers in
        ``config.filters[].mapLayers`` (frontend ``overlay-config-store.ts``:
        ``map.setFilter(layerId, expr)``, ``null`` on "select all"). A
        plate missing from that list kept its authored filter while its
        icons were filtered — a hidden-type place showed a plate on hover
        and stayed tappable (owner 2026-12-25). Every seed entry that
        carries a filter: a hover plate is listed whenever an icon layer
        it lifts is, and no listed hover id is foreign to the document."""
        from server.apps.basemaps.management.commands.map_seed import LAYERS

        documents = {**_hover_documents(), "huts": lib.HUTS_STYLE}
        by_slug = {entry["slug"]: entry for entry in LAYERS}
        filtered: list[tuple[str, list[str]]] = []
        for entry in LAYERS:
            for variant in (entry, *entry.get("variants", [])):
                for filt in (variant.get("config") or {}).get("filters", []):
                    filtered.append((entry["slug"], filt["mapLayers"]))
                    listed = filt["mapLayers"]
                    # KeyError = an overlay gained a filter but no document
                    # here: add it, the rule below must see its plates
                    document = documents[entry["slug"]]
                    by_id = {layer["id"]: layer for layer in document["layers"]}
                    for layer in document["layers"]:
                        if not _is_hover_id(layer["id"]):
                            continue
                        lifted = {
                            icon["id"] for icon in _icon_layers_of(layer["id"], by_id)
                        }
                        if lifted & set(listed):
                            assert layer["id"] in listed, (
                                entry["slug"],
                                filt["id"],
                                layer["id"],
                            )
                    for layer_id in listed:
                        if _is_hover_id(layer_id):
                            assert layer_id in by_id, (entry["slug"], filt["id"])
        # the seed's filtered entries: huts, accommodations, ten POI, transport
        assert len(filtered) == 13
        # the eleven overlays with hover plates and a working type filter
        for slug, prefix in (
            *((group, f"wd-{group}") for group in GROUPS),
            ("accommodations", "wd-accommodations"),
        ):
            (filt,) = by_slug[slug]["config"]["filters"]
            assert f"{prefix}-hover" in filt["mapLayers"], slug
            # beside the icon layers it lifts, never instead of them
            assert {f"{prefix}-clusters", prefix} <= set(filt["mapLayers"]), slug


def _selection_plates(document: dict[str, Any]) -> list[dict[str, Any]]:
    """The ``*-selected`` circle layers of a document (the twins end in
    ``-icon``)."""
    return [
        layer
        for layer in document["layers"]
        if layer["type"] == "circle"
        and "-selected" in layer["id"]
        and not layer["id"].endswith("-icon")
    ]


class TestSelectionPlates:
    """Advisor 2026-12-25 (the selection bugs): a selection plate is an
    OPAQUE disc the frontend raises ABOVE the icons — above the other
    band's twin included. The POI families' plates filtered on the count
    alone, so a minor plate matched MAIN-band places too and blanked a
    selected main-band icon (measured: centre pixels 100 % → 0 % for
    restaurant, outdoor_services, health). A plate now carries its OWN
    band's filter without the zoom gate (:func:`seed_lib.ungated_filter`):
    the kind / mode split stays — never a place of another band — and the
    gate goes: a selected place rings at any zoom. A family without a
    minor band binds its minor plate a filter that matches nothing.

    The twin publishes that ungated filter in the ``wd:selected_twins``
    manifest: the frontend prepares a twin from the icon layer's LIVE
    filter and stripped only ``step`` gates, so a transit twin kept its
    ``zoom >= n`` mode floors and a selected tram station lost its icon
    below z15 while its ring stayed.
    """

    @pytest.mark.parametrize("family", lib.POI_PRESENCE_FAMILIES)
    def test_presence_plates_keep_to_their_band(self, family: str) -> None:
        """Per family: the minor plate excludes the main band's kinds and
        vice versa, evaluated on raw places of NO importance far below
        every gate and floor (a plate rings them anyway — but only its own
        band's); a family without a minor band has a minor plate that
        matches nothing."""
        spec = lib.POI_PRESENCE_SPECS[family]
        layers = {layer["id"]: layer for layer in _bound(family)["layers"]}
        prefix = f"wd-basemap-{family}-"
        main, minor = layers[f"{prefix}selected"], layers[f"{prefix}minor-selected"]
        main_icons, minor_icons = (
            layers[f"{prefix}icons"],
            layers[f"{prefix}minor-icons"],
        )
        raw = {"count": 1, "importance": 0}
        main_kinds = spec.primary.kinds or ("any.kind",)
        if spec.primary.match_nothing:
            # a low-tier family (owner 2026-12-27): the main plate matches
            # NOTHING, the minor plate every raw place of the family
            assert not _matches(main["filter"], 12, **raw)
            assert not _matches(
                main["filter"], 18, category_identifier="any.kind", **raw
            )
            assert _matches(minor["filter"], 12, category_identifier="any.kind", **raw)
        elif spec.minor is None:
            # no minor band: the minor plate matches NOTHING — not even a
            # place of its own family (it matched every raw place and
            # covered the selected main-band twin)
            assert minor["filter"] == ["==", ["get", "count"], -1]
            assert not _matches(minor["filter"], 15, **raw)
        else:
            for kind in spec.minor.kinds or ("some.other.kind",):
                assert _matches(minor["filter"], 12, category_identifier=kind, **raw)
                assert not _matches(main["filter"], 12, category_identifier=kind, **raw)
        for kind in () if spec.primary.match_nothing else main_kinds:
            assert _matches(main["filter"], 12, category_identifier=kind, **raw), kind
            assert not _matches(minor["filter"], 12, category_identifier=kind, **raw), (
                kind
            )
        # each plate is its icons' filter without the gate: no zoom
        # clause, no floor — the icons keep theirs
        for plate, icons in ((main, main_icons), (minor, minor_icons)):
            assert plate["filter"] == lib.ungated_filter(icons["filter"])
            assert not lib._has_zoom(plate["filter"])
            assert "minzoom" not in plate

    def test_transit_plates_keep_to_their_mode_set(self) -> None:
        """``-stations-selected``, ``-stations-other-selected`` and
        ``-stops-selected`` each match their own mode set only — at a zoom
        where the icons' floors hide the station (a selected one rings
        anyway)."""
        layers = {
            layer["id"]: layer for layer in lib.transport_presence_style()["layers"]
        }
        home = {
            "location_type": 1,
            "adm0_iso": lib.TRANSPORT_PRESENCE_HOME_COUNTRY,
            "feed_onestop_id": lib.TRANSPORT_PRESENCE_HOME_FEED,
        }
        rich = {**home, "route_types_basic": '"[2]"', "route_onestop_ids": "r" * 200}
        one_of = {
            "stations": rich,  # a MAIN rail station (top tier)
            # a plain rail halt (its own band, below the overlays)
            "stations-halts": {
                **home,
                "route_types_basic": '"[2]"',
                "route_onestop_ids": "r" * 14,
            },
            "stations-other": {
                **home,
                "route_types_basic": '"[0]"',
                "route_onestop_ids": "r" * 40,
            },
            "stops": {"location_type": 0, "stop_name": "Brig, Weri"},
        }
        for band, feature in one_of.items():
            for other in one_of:
                plate = layers[f"wd-basemap-transit-{other}-selected"]
                assert _matches(plate["filter"], 12, **feature) is (other == band), (
                    band,
                    other,
                )
            icons = layers[f"wd-basemap-transit-{band}"]
            plate = layers[f"wd-basemap-transit-{band}-selected"]
            if band == "stations-halts":
                # the halts' plate = the plain halts only (their icons
                # carry the main stations below z13; the ring of a main
                # station is the main band's plate, at any zoom)
                assert plate["filter"] == lib._transport_presence_halt_plate_filter()
                assert plate["filter"][-1] == [
                    "!",
                    lib._transport_presence_main_station(),
                ]
            else:
                assert plate["filter"] == lib.ungated_filter(icons["filter"])
            assert not lib._has_zoom(plate["filter"])
            assert "minzoom" not in plate
            # the icons keep their floors — the stops band has none
            assert lib._has_zoom(icons["filter"]) is (band != "stops")

    @pytest.mark.parametrize("name", ("accommodations", *GROUPS))
    def test_an_overlays_plate_covers_exactly_what_its_icon_layers_draw(
        self, name: str
    ) -> None:
        """An overlay has ONE plate for its two icon layers: it matches a
        cluster or a raw place (the raw branch without the gate — a place
        below its floor and gate rings too) and nothing else."""
        document = _hover_documents()[name]
        by_id = {layer["id"]: layer for layer in document["layers"]}
        prefix = "wd-accommodations" if name == "accommodations" else f"wd-{name}"
        plate, clusters, raw_layer = (
            by_id[f"{prefix}-selected"],
            by_id[f"{prefix}-clusters"],
            by_id[prefix],
        )
        assert plate["filter"] == [
            "any",
            clusters["filter"],
            lib.ungated_filter(raw_layer["filter"]),
        ]
        assert _matches(plate["filter"], 5, count=2, importance=0)  # a cluster
        assert _matches(plate["filter"], 5, count=1, importance=0)  # a gated place
        assert not _matches(plate["filter"], 5, count=0)
        assert not lib._has_zoom(plate["filter"])

    def test_no_selection_filter_carries_a_zoom_clause(self) -> None:
        """The sweep over every seed document: every ``-selected`` plate
        filters exactly the icon layers it serves, without zoom (the
        layers its hover twin lifts; the huts plate its one icon layer);
        every ``-selected-icon`` twin matches nothing on its id at rest;
        every published twin filter is its icon layer's, ungated."""
        documents = {**_hover_documents(), "huts": lib.HUTS_STYLE}
        checked = 0
        for name, document in documents.items():
            by_id = {layer["id"]: layer for layer in document["layers"]}
            manifest = {
                entry["plate"]: entry
                for entry in document["metadata"].get(
                    lib.SELECTED_TWINS_METADATA_KEY, []
                )
            }
            for plate in _selection_plates(document):
                checked += 1
                where = (name, plate["id"])
                hover_id = lib._hover_plate_id(plate["id"])
                if hover_id in by_id:
                    served = _icon_layers_of(hover_id, by_id)
                else:
                    # the huts overlay has no hover plate: its plate
                    # serves its one icon layer
                    assert name == "huts", where
                    served = [by_id["wd-huts"]]
                ungated = [lib.ungated_filter(layer.get("filter")) for layer in served]
                expected = ungated[0] if len(ungated) == 1 else ["any", *ungated]
                if plate["id"] == "wd-basemap-transit-stations-halts-selected":
                    # the plain halts only: the ungated band filter would
                    # admit the main stations (they draw in the halts band
                    # below z13; their ring is the main band's plate)
                    expected = lib._transport_presence_halt_plate_filter()
                assert plate.get("filter", True) == expected, where
                assert not lib._has_zoom(plate.get("filter")), where
                twin = by_id[plate["id"] + "-icon"]
                assert twin["filter"] == lib.matches_nothing(
                    manifest[plate["id"]]["id"]
                )
                assert not lib._has_zoom(twin["filter"])
                entry = manifest[plate["id"]]
                assert entry["filter"] == lib.ungated_filter(
                    by_id[entry["icons"]].get("filter")
                ), where
                assert not lib._has_zoom(entry["filter"]), where
        # huts, accommodations, ten POI overlays, two transport bands,
        # accommodations presence, ten families × two bands, four
        # transit bands (1 + 1 + 10 + 2 + 1 + 20 + 4)
        assert checked == 39

    def test_the_transit_twins_publish_filters_without_their_floors(self) -> None:
        """The advisor's case: a tram station's icons start at z15, so the
        twin — prepared from the icon layer's filter minus ``step`` gates
        — lost its icon below z15 and kept only its ring. The manifest
        carries the ungated filter now: no zoom clause, the station in."""
        document = lib.transport_presence_style()
        layers = {layer["id"]: layer for layer in document["layers"]}
        manifest = {
            entry["twin"]: entry
            for entry in document["metadata"][lib.SELECTED_TWINS_METADATA_KEY]
        }
        home = {
            "location_type": 1,
            "adm0_iso": lib.TRANSPORT_PRESENCE_HOME_COUNTRY,
            "feed_onestop_id": lib.TRANSPORT_PRESENCE_HOME_FEED,
        }
        # (twin, the station's modes, its route list, a zoom BELOW the floor)
        cases = (
            ("wd-basemap-transit-stations-other-selected-icon", '"[0]"', "r" * 40, 14),
            ("wd-basemap-transit-stations-selected-icon", '"[2]"', "r" * 200, 11),
            ("wd-basemap-transit-stations-halts-selected-icon", '"[2]"', "r" * 14, 11),
        )
        for twin_id, modes, routes, below in cases:
            entry = manifest[twin_id]
            station = {**home, "route_types_basic": modes, "route_onestop_ids": routes}
            floored = layers[entry["icons"]]["filter"]
            assert lib._has_zoom(floored)  # the icons keep their floors…
            assert not _matches(floored, below, **station)  # …which hide it below
            assert not lib._has_zoom(entry["filter"])
            assert _matches(entry["filter"], below, **station)
            if entry["plate"] == "wd-basemap-transit-stations-halts-selected":
                # the halts' twin publishes the ungated band (the plain
                # halts AND the main stations below z13 — a main station
                # clicked at z12 is named through this twin); its plate
                # rings the plain halts only
                assert entry["filter"] == lib.ungated_filter(floored)
                assert entry["filter"][-1] != [
                    "!",
                    lib._transport_presence_main_station(),
                ]
            else:
                assert entry["filter"] == layers[entry["plate"]]["filter"]
        # the stops have no floor: published as is
        stops = manifest["wd-basemap-transit-stops-selected-icon"]
        assert stops["filter"] == layers["wd-basemap-transit-stops"]["filter"]

    def test_ungated_filter_drops_every_zoom_dependent_clause(self) -> None:
        """The generic helper: read as ``all`` / ``any``; every clause
        in which ``["zoom"]`` appears is dropped as TRUE (true where the
        layer draws everything); one clause left is unwrapped."""
        count = ["==", ["get", "count"], 1]
        kinds = ["match", ["get", "category_identifier"], ["a.b"], True, False]
        gate = [
            ">=",
            ["get", "importance"],
            ["step", ["zoom"], 60, 15, 60, 16, 48, 17, 0],
        ]

        def zoom_floor(zoom: int) -> list[Any]:
            return [">=", ["zoom"], zoom]

        a = ["==", ["get", "a"], 1]
        b = ["==", ["get", "b"], 1]
        c = ["==", ["get", "c"], 1]
        # a step gate inside a comparison, a bare True: dropped; one
        # clause left — unwrapped
        assert lib.ungated_filter(["all", count, True, gate]) == count
        assert lib.ungated_filter(["all", count, kinds, gate]) == [
            "all",
            count,
            kinds,
        ]
        # floors inside alternatives: the alternative keeps its zoom-free
        # clauses
        assert lib.ungated_filter(
            ["all", a, ["any", ["all", b, zoom_floor(12)], ["all", c, zoom_floor(13)]]]
        ) == ["all", a, ["any", b, c]]
        # …but a bare floor among the alternatives ("everything from z15")
        # makes the clause TRUE where the layer draws everything — the
        # transit floor clause, gone for good
        assert (
            lib.ungated_filter(
                [
                    "all",
                    a,
                    [
                        "any",
                        ["all", b, zoom_floor(12)],
                        ["all", c, zoom_floor(13)],
                        zoom_floor(15),
                    ],
                ]
            )
            == a
        )
        # only floors: TRUE where the layer draws everything — gone
        assert lib.ungated_filter(["any", zoom_floor(12), zoom_floor(13)]) is True
        assert lib.ungated_filter(["all", a, zoom_floor(12)]) == a
        # a negated floor, a case on zoom: zoom-dependent as a whole
        assert lib.ungated_filter(["!", zoom_floor(12)]) is True
        assert lib.ungated_filter(["case", zoom_floor(12), a, b]) is True
        # without zoom an equal copy (never the same object); no filter
        # is everything
        case = ["case", a, False, True]
        copy = lib.ungated_filter(case)
        assert copy == case and copy is not case
        assert lib.ungated_filter(None) is True
        # the real transit band: the stations and their modes stay, the
        # floors go
        stations = lib._transport_presence_station_filter(main=False)
        ungated = lib.ungated_filter(stations)
        assert not lib._has_zoom(ungated)
        assert ungated[1:3] == stations[1:3]
        assert ungated[-1] == [
            "!",
            [
                "any",
                *lib._route_type_conditions(2, subset=True),
                *lib._route_type_conditions(1, subset=True),
            ],
        ]


class TestLabels:
    """Owner 2026-12-27 (binding): "don't show labels for presence …
    except very important transport (e.g. main stations)". No passive
    presence carries a name — not hospitals/clinics (z16 → none), not
    accommodations (z17 → none), not the trailhead/rail halts (z16 →
    none), not tram/bus/ferry/lift stations, not restaurants (already).
    The MAIN rail/metro stations — the round-3 route-rich proxy at its
    highest bar, ``route_onestop_ids`` longer than 150 chars (Zürich HB,
    Bern, Basel SBB, Luzern, Genève, Interlaken Ost …) — are the one
    named band, from z13."""

    def test_no_presence_names_but_the_main_stations(self) -> None:
        documents = {
            **{family: _bound(family) for family in lib.POI_PRESENCE_FAMILIES},
            "accommodations-presence": lib.accommodations_presence_style(),
            "transport-stops-presence": lib.transport_presence_style(),
        }
        for name, document in documents.items():
            named = [
                layer["id"]
                for layer in document["layers"]
                if layer["type"] == "symbol" and "text-field" in layer["layout"]
            ]
            assert named == (
                ["wd-basemap-transit-stations"]
                if name == "transport-stops-presence"
                else []
            ), (name, named)
            for layer in document["layers"]:
                # no orphan text paint on the unnamed layers either
                if layer["id"] != "wd-basemap-transit-stations":
                    assert not any(key.startswith("text-") for key in layer["paint"]), (
                        name,
                        layer["id"],
                    )
        # the main-station band: named from z13, 13 px from z16, the
        # shared anchor policy with the rail offset
        stations = {
            layer["id"]: layer for layer in lib.transport_presence_style()["layers"]
        }["wd-basemap-transit-stations"]
        assert stations["layout"]["text-field"] == [
            "coalesce",
            ["get", "stop_name"],
            "",
        ]
        assert stations["layout"]["text-size"] == ["step", ["zoom"], 0, 13, 12, 16, 13]
        assert stations["layout"]["text-variable-anchor"] == ["left", "right"]
        assert stations["layout"]["text-radial-offset"] == 1.0
        assert stations["filter"][-2] == lib._transport_presence_main_station()
        assert stations["filter"][-1] == [">=", ["zoom"], 13]
        assert stations["minzoom"] == lib.TRANSPORT_PRESENCE_MAIN_FLOOR == 13
        assert lib.TRANSPORT_PRESENCE_MAIN_IDS_LENGTH == 150
        # the > 45 trailhead rule is gone: Kandersteg (50) is a plain,
        # unnamed halt now
        assert stations["filter"][-2][2] == 150

    def test_the_presence_bands_label_fields_are_inert(self) -> None:
        """The rows' label zooms are history: the template reads no label
        binding, the schema's label keys are optional, the seed binds
        none."""
        template = lib.STYLE_TEMPLATES[(lib.POI_PRESENCE_TEMPLATE, "full")]
        tokens = binding.binding_tokens(template)
        schema = lib.STYLE_TEMPLATE_SCHEMAS[(lib.POI_PRESENCE_TEMPLATE, "full")]
        inert = (
            "label_min_zoom",
            "label_later_zoom",
            "primary_label_early_zoom",
            "primary_label_early_filter",
            "primary_label_min_importance",
            "minor_label_min_importance",
            "minor_label_early_zoom",
            "minor_label_early_filter",
            "minor_label_min_zoom",
            "minor_label_later_zoom",
        )
        assert not set(inert) & tokens, tokens  # the template reads none
        assert "max_label_zoom" in tokens  # the tile URL's, still
        for key in inert:
            assert "default" in schema[key], key
            assert "Unused since 2026-12-27" in schema[key]["description"]
        for family in lib.POI_PRESENCE_FAMILIES:
            values = lib.poi_presence_bindings(family)
            assert not set(inert) & set(values), (family, values)
        # a row bound before (carrying the keys) still binds
        values = binding.effective_values(
            schema,
            {
                **lib.poi_presence_bindings("restaurant"),
                "label_min_zoom": 17,
                "label_later_zoom": 18,
            },
            binding.builtin_binding_values(
                "restaurant-presence", float(lib.poi_presence_floor("restaurant")), None
            ),
        )
        bound = binding.bind_style(template, values)
        assert bound["layers"][2]["id"] == "wd-basemap-restaurant-selected-icon"


class TestTransitBands:
    def test_mode_floors(self) -> None:
        assert lib.TRANSPORT_PRESENCE_STATION_FLOOR == 12
        assert lib.TRANSPORT_PRESENCE_MAIN_FLOOR == 13
        assert lib.TRANSPORT_PRESENCE_BUS_FLOOR == 15
        assert lib.TRANSPORT_PRESENCE_STOP_FLOOR == 16
        stations = _icons(lib.transport_presence_style())["wd-basemap-transit-stations"]
        # the MAIN stations ride the top tier from z13 only (advisor
        # 2026-12-27: a station must not cull a town label at z12)
        assert stations["minzoom"] == 13
        flt = stations["filter"]
        assert flt[:3] == [
            "all",
            ["==", ["get", "location_type"], 1],
            lib._transport_presence_not_a_foreign_twin(),
        ]
        bands = flt[3][1:]
        # z12: rail/metro + the lifts; z13: ferry; then the catch-all band
        # (advisor 2026-12-27): REAL stations — two routes or more — from
        # z15, every station (single-route bus "stations" included) from
        # z16, the stops' floor
        assert [band[-1] for band in bands[:2]] == [
            [">=", ["zoom"], z] for z in (12, 13)
        ]
        assert bands[2] == [
            "all",
            lib._transport_presence_multi_route(),
            [">=", ["zoom"], 15],
        ]
        assert bands[3] == [">=", ["zoom"], 16]
        assert bands[2][1][2] == lib.TRANSPORT_PRESENCE_MULTI_ROUTE_IDS_LENGTH == 20
        # the main layer keeps rail/metro AND the route-rich stations only
        assert flt[4][0] == "any" and flt[5] == lib._transport_presence_main_station()
        tram = {0, 11}
        assert not tram & {basic for _zoom, basic in lib.TRANSPORT_PRESENCE_MODE_FLOORS}

    def test_stops_are_standalone_and_low_tier(self) -> None:
        document = lib.transport_presence_style()
        layers = {layer["id"]: layer for layer in document["layers"]}
        stops = layers["wd-basemap-transit-stops"]
        assert stops["minzoom"] == 16
        assert stops["filter"] == lib._transport_presence_stops_filter()
        assert stops["metadata"] == {"wd:placement": lib.PLACEMENT_STREET_LABELS}
        # plates and twins carry no floor (a picked place shows below it)
        assert "minzoom" not in layers["wd-basemap-transit-stops-selected"]
        assert "wd-basemap-transit-stops-selected-icon" in layers
        # the legacy ids the frontend claims are untouched
        assert "wd-basemap-transit-stations" in layers
        assert "wd-basemap-transit-stations-selected-icon" in layers
        assert "wd-basemap-transit-stations-label" not in layers
        assert document["metadata"]["wd:selected_twins"] == [
            {
                "plate": "wd-basemap-transit-stations-other-selected",
                "twin": "wd-basemap-transit-stations-other-selected-icon",
                "icons": "wd-basemap-transit-stations-other",
                "id": "onestop_id",
                # the twin publishes the ungated filter — its plate's
                "filter": layers["wd-basemap-transit-stations-other-selected"][
                    "filter"
                ],
            },
            {
                "plate": "wd-basemap-transit-stations-selected",
                "twin": "wd-basemap-transit-stations-selected-icon",
                "icons": "wd-basemap-transit-stations",
                "id": "onestop_id",
                "filter": layers["wd-basemap-transit-stations-selected"]["filter"],
            },
            {
                "plate": "wd-basemap-transit-stations-halts-selected",
                "twin": "wd-basemap-transit-stations-halts-selected-icon",
                "icons": "wd-basemap-transit-stations-halts",
                "id": "onestop_id",
                # the twin publishes the ungated band filter (plain halts
                # AND main stations below z13), not the plate's
                "filter": lib.ungated_filter(
                    layers["wd-basemap-transit-stations-halts"]["filter"]
                ),
            },
            {
                "plate": "wd-basemap-transit-stops-selected",
                "twin": "wd-basemap-transit-stops-selected-icon",
                "icons": "wd-basemap-transit-stops",
                "id": "onestop_id",
                "filter": layers["wd-basemap-transit-stops-selected"]["filter"],
            },
        ]

    @pytest.mark.parametrize(
        ("serialized", "expected"),
        [
            ("[2]", {"2"}),
            ('"[2]"', {"2"}),  # MLT: quoted, no spaces
            ("[0, 3]", {"0", "3"}),  # Transitland MVT
            ('"[0,3]"', {"0", "3"}),  # MLT
            ("[0, 2, 11]", {"0", "2", "11"}),
            ('"[0,2,11]"', {"0", "2", "11"}),
            ('"[1,12]"', {"1", "12"}),  # metro ≠ monorail ≠ trolleybus
            ("[700, 705]", set()),  # extended codes arrive reduced
            ("[]", set()),
        ],
    )
    def test_route_type_needles_match_both_serializations(
        self, serialized: str, expected: set[str]
    ) -> None:
        """The needles are evaluated the way MapLibre's ``in`` does
        (substring) on the string the client really receives."""
        found = {
            str(code)
            for code in (0, 1, 2, 3, 4, 5, 6, 7, 11, 12)
            if any(
                needle in serialized
                for needle in (
                    cond[1] for cond in lib._route_type_conditions(code, subset=True)
                )
            )
        }
        assert found == expected, serialized


class TestOverlays:
    def test_raw_icons_start_in_the_transition_zone(self) -> None:
        """Owner 2026-12-24 (round 3, "the overlay shows very little at z13
        and more when zooming out"): the overlay's raw layer draws from the
        transition zone's start (``cluster_max_zoom + 1``) with the family's
        graduation gate (places at or above the threshold are raw there),
        so the density grows monotonically with zoom; the clusters (count
        > 1) fill in below the threshold."""
        for group in GROUPS:
            spec = lib.AMENITY_OVERLAYS[group]
            values = lib.poi_bindings(group)
            assert values["raw_min_zoom"] == spec.raw_min_zoom
            assert values["raw_filter"] == lib.poi_raw_filter(spec)
            assert spec.raw_min_zoom == max(spec.cluster_max_zoom + 1, spec.min_zoom)
            # the gate opens at the threshold the tiles graduate at, from
            # the raw floor on, and its later stops are the family's own
            assert spec.gate[0] == (spec.raw_min_zoom, spec.graduation), group
            assert (
                values["tile_extra_params"]
                == f"&importance_threshold={spec.graduation}"
            )
            assert lib.tile_extra_params_problem(values["tile_extra_params"]) is None
            # the subset twin keeps the old floor and the never-graduating URL
            subset = lib.poi_bindings(group, "subset")
            assert subset["raw_min_zoom"] == spec.subset_raw_min_zoom
            assert subset["tile_extra_params"] == lib.POI_TILE_EXTRA_PARAMS
        # accommodations keep their own, unchanged
        for family in lib.POI_PRESENCE_FAMILIES:
            # one tile URL for the overlay and its presence (design D5)
            assert (
                lib.poi_presence_bindings(family)["tile_extra_params"]
                == lib.poi_bindings(family)["tile_extra_params"]
            )
            # the overlay's bands never run behind the presence's: at every
            # presence stop the overlay admits at least as many places
            overlay_gate = lib.AMENITY_OVERLAYS[family].gate
            presence_gate = lib.POI_PRESENCE_SPECS[family].primary.gate or ()
            for zoom, threshold in presence_gate:
                admitted = [t for z, t in overlay_gate if z <= zoom]
                assert admitted and admitted[-1] <= threshold, (family, zoom)

    def test_overlay_raw_layer_is_gated_sorted_and_collision_aware(self) -> None:
        for group in GROUPS:
            spec = lib.AMENITY_OVERLAYS[group]
            document = _bound_overlay(group)
            raw = document["layers"][-1]
            assert raw["id"] == f"wd-{group}"
            assert raw["minzoom"] == spec.raw_min_zoom
            assert raw["filter"] == [
                "all",
                ["==", ["get", "count"], 1],
                lib.importance_gate(spec.gate),
            ]
            layout = raw["layout"]
            # 3 px at z12–13 (advisor 2026-12-27), the former ladder from z14
            assert (
                layout["icon-padding"]
                == lib._OVERLAY_ICON_PADDING
                == [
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
            )
            assert layout["symbol-sort-key"] == lib._poi_sort_key()
            assert layout["text-optional"] is True
            # names only from z14 (the overlay sits above the village
            # labels: a symbol's name would evict them — an empty
            # text-field places no box), the shared anchor policy with
            # the overlays' offset ladder
            assert layout["text-field"] == ["step", ["zoom"], "", 14, ["get", "name"]]
            assert layout["text-variable-anchor"] == ["left", "right"]
            assert layout["text-radial-offset"] == [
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
            assert "text-anchor" not in layout
            assert layout["text-padding"] == 2 and layout["text-max-width"] == 8
            assert "text-translate" not in raw["paint"]
            # clusters: always drawn, never claiming (owner 2026-12-28),
            # sorted for the draw order
            layer_ids = [layer["id"] for layer in document["layers"]]
            assert layer_ids == [
                f"wd-{group}-hover",
                f"wd-{group}-clusters",
                f"wd-{group}-selected",
                f"wd-{group}-selected-icon",
                f"wd-{group}",
            ]
            clusters = document["layers"][1]
            assert clusters["id"] == f"wd-{group}-clusters"
            assert clusters["layout"]["icon-allow-overlap"] is True
            assert clusters["layout"]["icon-ignore-placement"] is True
            assert "icon-overlap" not in clusters["layout"]
            assert clusters["layout"]["symbol-sort-key"] == lib._cluster_sort_key()
            assert clusters["minzoom"] == spec.min_zoom
            # the subset twin takes the same raw floor, static filter
            subset = _bound_overlay(group, "subset")
            assert subset["layers"][1]["minzoom"] == spec.subset_raw_min_zoom
            assert subset["layers"][1]["filter"] == lib.POI_RAW_COUNT_FILTER

    def test_subset_bindings_carry_no_raw_filter(self) -> None:
        for group in GROUPS:
            values = lib.poi_bindings(group, "subset")
            assert "raw_filter" not in values
            assert set(values) <= set(
                lib.STYLE_TEMPLATE_SCHEMAS[(lib.POI_OVERLAY_TEMPLATE, "subset")]
            )


class TestComposition:
    def _basemap(self) -> dict[str, Any]:
        return json.loads((FIXTURES / "wd-outdoor-base-mtk-hill.json").read_text())

    def _blocks(self) -> list[dict[str, Any]]:
        """The five presence blocks, highest collision priority first (the
        order the serve path and the dump hand to the composer)."""
        blocks = [lib.transport_presence_style(), lib.accommodations_presence_style()]
        blocks += [_bound(family) for family in lib.POI_PRESENCE_FAMILIES]
        return sorted(
            blocks, key=lambda block: lib.presence_serve_key(str(block["name"]))
        )

    #: Lowest priority first — a LATER layer is placed first and wins a
    #: collision (verified in MapLibre GL JS), so the first serve-order
    #: block (transit) ends up last, directly under the keeper band.
    HIGH_TIER = PRESENCE_STACK
    LOW_TIER = PRESENCE_LOW_STACK

    def test_high_tier_at_the_keeper_band_low_tier_below_the_street_labels(
        self,
    ) -> None:
        out = lib.compose_basemap_style(self._basemap(), self._blocks())
        ids = [layer["id"] for layer in out["layers"]]
        # the HIGH tier ends at the presence cap — the rank ≥ 15 place
        # labels (advisor 2026-12-27: a hamlet name wins against a passive
        # icon, loses against an active overlay icon) — then those labels,
        # the overlay slot, the plain rail halts (just below the slot) and
        # the first keeper (the overlay anchor) — place rank ≤ 14 and the
        # peaks sit above it
        cap = ids.index("place_point_label_rank_3_ge15")
        assert ids[cap - len(self.HIGH_TIER) : cap] == self.HIGH_TIER
        after = ids[cap:]
        assert after[:2] == [
            "place_point_label_rank_3_ge15",
            "place_line_label_rank_3",
        ]
        assert after[2 : 2 + len(PRESENCE_HALTS_STACK)] == PRESENCE_HALTS_STACK
        assert after[2 + len(PRESENCE_HALTS_STACK)] == "place_peak_label_rank_3"
        assert ids.index("place_peak_label_rank_3") == lib.keeper_label_index(
            out["layers"]
        )
        assert ids.index("place_point_label_rank_3_le14") > ids.index(
            "place_peak_label_rank_3"
        )
        # the LOW tier sits BELOW the first street label in style order
        # (road_path_label): placed after every street name, it yields
        street = ids.index("road_path_label")
        assert ids[street - len(self.LOW_TIER) : street] == self.LOW_TIER
        assert ids[street + 1 : street + 5] == [
            "road_aerialway_label",
            "road_rail_label",
            "road_ferry_label",
            "road_minor_label",
        ]
        # restaurant's plate/twin (and its dead minor band) are in the
        # high group: circles and matches-nothing twins take no collision
        assert len(ids) == len(set(ids))
        # the rail/metro stations: the last layers of the style, placed
        # before every label (Bern HB wins against the "Bern" label)
        assert ids[-len(PRESENCE_TOP_STACK) :] == PRESENCE_TOP_STACK

    def test_street_label_index(self) -> None:
        mtk = self._basemap()["layers"]
        assert mtk[lib.street_label_index(mtk)]["id"] == "road_path_label"
        # the OpenFreeMap family lists its labels at the END of the
        # style (placed first): the band goes below the highway names
        ofm = [
            {"id": "fill", "type": "fill"},
            {
                "id": "water_name_point_label",
                "type": "symbol",
                "layout": {"text-field": "x"},
            },
            {
                "id": "highway-name-path",
                "type": "symbol",
                "layout": {"text-field": "x"},
            },
            {
                "id": "highway-name-minor",
                "type": "symbol",
                "layout": {"text-field": "x"},
            },
            {"id": "peak-rank1", "type": "symbol", "layout": {"text-field": "x"}},
            {"id": "label_city", "type": "symbol", "layout": {"text-field": "x"}},
        ]
        assert lib.street_label_index(ofm) == 2
        out = lib.compose_basemap_style({"layers": deepcopy(ofm)}, self._blocks())
        assert [layer["id"] for layer in out["layers"]][: 3 + len(self.LOW_TIER)] == [
            "fill",
            "water_name_point_label",
            *self.LOW_TIER,
            "highway-name-path",
        ]
        # no street labels: before the first text layer below the presence
        # cap (a village label is the cap itself — above the high tier)
        custom = [
            {"id": "a", "type": "fill"},
            {"id": "label_other", "type": "symbol", "layout": {"text-field": "x"}},
            {
                "id": "place_peak_label_rank_3",
                "type": "symbol",
                "layout": {"text-field": "x"},
            },
            {"id": "city", "type": "symbol", "layout": {"text-field": "x"}},
        ]
        assert lib.street_label_index(custom) == 1
        # the village labels are the cap: nothing of the high or low tier
        # goes above them, and the interactive overlays' band (the first
        # keeper) starts right after them
        village_cap = [
            {"id": "a", "type": "fill"},
            {
                "id": "place_point_label_rank_3_ge15",
                "type": "symbol",
                "layout": {"text-field": "x"},
            },
            {
                "id": "place_peak_label_rank_3",
                "type": "symbol",
                "layout": {"visibility": "visible"},
            },
            {
                "id": "place_point_label_rank_3_le14",
                "type": "symbol",
                "layout": {"text-field": "x"},
            },
        ]
        assert lib.presence_cap_index(village_cap) == 1
        assert lib.keeper_label_index(village_cap) == 2
        assert lib.street_label_index(village_cap) is None
        # the ≤ 14 split is a keeper by prefix (it keeps the rank_3 prefix
        # without the ≥ 15 suffix): the frontend's and our band detection
        # read the first keeper, ``place_peak_label_rank_3``, either way
        assert not "place_point_label_rank_3_le14".startswith(
            lib.VILLAGE_LABEL_PREFIXES
        )
        assert "place_point_label_rank_3_le14".startswith("place_point_label_rank_3")
        # no label at all below the keeper band: the low tier joins the
        # keeper band (below the high tier) instead of vanishing
        bare = [
            {"id": "a", "type": "fill"},
            {
                "id": "place_peak_label_rank_3",
                "type": "symbol",
                "layout": {"text-field": "x"},
            },
        ]
        assert lib.street_label_index(bare) is None
        out = lib.compose_basemap_style({"layers": deepcopy(bare)}, self._blocks())
        ids = [layer["id"] for layer in out["layers"]]
        assert ids[0] == "a"
        assert ids[-len(PRESENCE_TOP_STACK) :] == PRESENCE_TOP_STACK
        assert ids[-len(PRESENCE_TOP_STACK) - 1] == "place_peak_label_rank_3"
        # the low tier right under the high tier — never after it (a later
        # layer is placed first and would outrank the high tier); without
        # rank-≥15 labels the plain halts sit right under the keeper, above
        # every high tier (their slot is the overlays', right below it)
        assert ids[1 : -len(PRESENCE_TOP_STACK) - 1] == [
            *self.LOW_TIER,
            *self.HIGH_TIER,
            *PRESENCE_HALTS_STACK,
        ]

    def test_serve_order_is_explicit(self) -> None:
        assert (
            lib.presence_serve_key("transport-stops-presence")
            < (lib.presence_serve_key("health_and_emergency-presence"))
            < lib.presence_serve_key("restaurant-presence")
        )
        assert lib.presence_serve_key("zzz-presence")[0] == len(
            lib.PRESENCE_SERVE_ORDER
        )
        # the composer keeps the caller's priority order (first block wins,
        # composed last): the reverse input is the reverse stack
        out = lib.compose_basemap_style(self._basemap(), list(reversed(self._blocks())))
        ids = [layer["id"] for layer in out["layers"]]
        keeper = ids.index("place_peak_label_rank_3")
        assert ids[keeper - len(self.HIGH_TIER) : keeper] != self.HIGH_TIER
        assert ids.index("wd-basemap-restaurant-icons") > ids.index(
            "wd-basemap-transit-stops"
        )

    def test_composition_revision_bumped(self) -> None:
        # 8: overlays above the village labels, the presence below them
        # (owner 2026-12-27); 7: every POI family composes a presence block
        assert lib.STYLE_COMPOSITION_REVISION == 8


class TestAccommodationsPresence:
    def test_floor_no_names_collision_aware(self) -> None:
        document = lib.accommodations_presence_style()
        icons = _icons(document)["wd-basemap-accommodations-icons"]
        assert icons["minzoom"] == lib.ACCOMMODATIONS_PRESENCE_FLOOR == 14
        assert document["sources"]["wd-basemap-accommodations"]["minzoom"] == 14
        # collision-aware as before (the always-drawn form was withdrawn
        # 2026-12-27, pending the advisor discussion); never named
        assert "icon-allow-overlap" not in icons["layout"]
        assert "icon-ignore-placement" not in icons["layout"]
        assert "text-field" not in icons["layout"]
        assert icons["layout"]["icon-padding"] == lib._PRESENCE_ICON_PADDING
        assert [layer["id"] for layer in document["layers"]] == [
            "wd-basemap-accommodations-hover",
            "wd-basemap-accommodations-selected",
            "wd-basemap-accommodations-selected-icon",
            "wd-basemap-accommodations-icons",
        ]


class TestTransportOverlay:
    def test_full_profile_merges_names_into_the_icon_bands(self) -> None:
        document = lib.TRANSPORT_STYLE
        ids = [layer["id"] for layer in document["layers"]]
        assert "transport-stops-labels" not in ids
        assert "transport-stops-labels-detail" not in ids
        icons = next(
            layer
            for layer in document["layers"]
            if layer["id"] == "transport-stops-icons"
        )
        assert icons["layout"]["text-optional"] is True
        assert icons["layout"]["text-size"] == ["step", ["zoom"], 0, 15, 11, 16, 12]
        assert icons["layout"]["text-radial-offset"] == 0.8
        detail = next(
            layer
            for layer in document["layers"]
            if layer["id"] == "transport-stops-icons-detail"
        )
        assert detail["layout"]["text-size"] == [
            "interpolate",
            ["linear"],
            ["zoom"],
            17,
            12,
            19,
            14,
        ]
        # the subset twin keeps its separate, subset-clean label layers
        subset_ids = [layer["id"] for layer in lib.TRANSPORT_STYLE_SUBSET["layers"]]
        assert "transport-stops-labels" in subset_ids
        assert all(
            "text-optional" not in (layer.get("layout") or {})
            for layer in lib.TRANSPORT_STYLE_SUBSET["layers"]
        )


class TestDensityNeverDropsWhenZoomingIn:
    """Advisor 2026-12-24 (round 3 frames): groceries showed FEWER icons at
    z13 than at z12 — the tiles are practically unclustered from the
    transition zone's second zoom, so a flat importance bar until the old
    ladder began hid four out of five places."""

    def test_every_gate_is_a_non_increasing_ladder_from_the_transition(
        self,
    ) -> None:
        for group, spec in lib.AMENITY_OVERLAYS.items():
            zooms = [zoom for zoom, _bar in spec.gate]
            bars = [bar for _zoom, bar in spec.gate]
            assert zooms == sorted(set(zooms)), group
            assert bars == sorted(bars, reverse=True), group
            assert zooms[0] == spec.raw_min_zoom, group
            assert bars[-1] == 0, group
            assert bars[0] == spec.graduation, group

    def test_the_bar_falls_while_the_places_graduate(self) -> None:
        """Groceries (clusters through z11): 60 at z12, 50 at z13, 45 at
        z14, everything from z15 — never a plateau at the graduation bar."""
        assert lib.AMENITY_OVERLAYS["groceries"].gate == (
            (12, 60),
            (13, 50),
            (14, 45),
            (15, 0),
        )
        # the family's own later steps still only ever lower the bar
        assert lib.AMENITY_OVERLAYS["restaurant"].gate == (
            (12, 60),
            (13, 50),
            (14, 45),
            (16, 0),
        )

    def test_the_cluster_layer_is_just_a_little_bigger_without_a_count(self) -> None:
        """Owner 2026-12-27: "I don't like the number position. Don't show
        the number. Just a little bigger (1.1 to 1.4×, max 8)." — the
        full-profile cluster layers carry no text at all; the icon is the
        category icon scaled by the member count, 1.1× at 2 → 1.4× at ≥ 8
        (linear in between; MapLibre clamps beyond the outer stops)."""
        assert lib._CLUSTER_COUNT_SCALE == [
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
        documents = [_bound_overlay(group) for group in GROUPS]
        documents.append(lib.ACCOMMODATIONS_STYLE)
        for document in documents:
            clusters = next(
                layer
                for layer in document["layers"]
                if layer["id"].endswith("-clusters")
            )
            assert clusters["filter"][:2] == [">", ["get", "count"]], document["name"]
            assert not any(key.startswith("text-") for key in clusters["layout"])
            assert not any(key.startswith("text-") for key in clusters["paint"])
            assert "to-string" not in json.dumps(clusters)
            # the count scale rides every icon-size stop
            stops = clusters["layout"]["icon-size"][4::2]
            assert stops and all(lib._CLUSTER_COUNT_SCALE in stop for stop in stops)
        # the subset twin has no text either (as before)
        for group in GROUPS:
            subset = _bound_overlay(group, "subset")
            assert "text-field" not in json.dumps(subset["layers"][1]["layout"])


class TestRailAndMetroStations:
    def test_stations_are_collision_aware_and_placed_first(self) -> None:
        document = lib.transport_presence_style()
        layers = {layer["id"]: layer for layer in document["layers"]}
        stations = layers["wd-basemap-transit-stations"]
        assert "icon-allow-overlap" not in stations["layout"]
        assert stations["layout"]["icon-padding"] == 3
        # the whole band rides the top tier: hover, plate, twin, icons
        for suffix in ("-hover", "-selected", "-selected-icon", ""):
            layer = layers[f"wd-basemap-transit-stations{suffix}"]
            assert layer["metadata"] == {"wd:placement": lib.PLACEMENT_TOP}, suffix
        # the other modes stay in the keeper band
        assert "metadata" not in layers["wd-basemap-transit-stations-other"]

    def test_the_top_tier_is_the_end_of_the_style(self) -> None:
        doc = {
            "layers": [
                {"id": "fill", "type": "fill"},
                {
                    "id": "place_peak_label_rank_3",
                    "type": "symbol",
                    "layout": {"text-field": "x"},
                },
                {"id": "city", "type": "symbol", "layout": {"text-field": "x"}},
            ]
        }
        out = lib.compose_basemap_style(doc, [lib.transport_presence_style()])
        ids = [layer["id"] for layer in out["layers"]]
        assert ids[-4:] == [
            "wd-basemap-transit-stations-hover",
            "wd-basemap-transit-stations-selected",
            "wd-basemap-transit-stations-selected-icon",
            "wd-basemap-transit-stations",
        ]
        # the city label stays right where the basemap put it
        assert ids.index("city") == len(ids) - 5

    def test_a_foreign_feeds_copy_of_a_swiss_station_is_dropped(self) -> None:
        """Transitland lists Zürich HB twice, 57 m apart (SBB's record and
        NS International's ``f-u-nl`` stop area) — inside Switzerland only
        the Swiss feed draws."""
        station_filter = lib._transport_presence_station_filter(main=True)
        assert lib._transport_presence_not_a_foreign_twin() in station_filter
        assert lib._transport_presence_not_a_foreign_twin() == [
            "!",
            [
                "all",
                ["==", ["get", "adm0_iso"], "CH"],
                ["!=", ["get", "feed_onestop_id"], "f-u0-switzerland"],
            ],
        ]
        # the selection plate shows the same stations: its filter is the
        # band's without the zoom floors — the floors clause (a bare
        # ``any`` of zoom bands) is the only one dropped
        floored = lib._transport_presence_station_filter(main=True)
        ungated = lib.ungated_filter(floored)
        assert floored[3][0] == "any" and lib._has_zoom(floored[3])
        assert ungated == ["all", *floored[1:3], floored[4]]
        assert not lib._has_zoom(ungated)
