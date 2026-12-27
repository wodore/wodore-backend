"""Overlay slots: places above routes (owner report 2026-12-10 — "hut is
below ski routes and other more base layers").

Before this change the registry held ``background`` and ``ways`` only, and
every non-area overlay — the lines (hiking, MTB, cycling, slopes, ski
tours, snowshoe) and the symbols (huts, accommodations, transport stops,
the ten POI families) alike — sat in an unanchored ``ways``. The client
then placed both at one insertion point and the toggle order decided the
stacking: the ski route toggled after the huts drew over them.

* SEED DEFINITIONS (no database): four slots stacking
  background < routes < places < ways; slot and order pinned per overlay;
  one anchor per slot on every vector basemap, each naming a layer of
  THAT style — inline documents, and the committed layer snapshots of
  the external styles (``fixtures/style_layers/``); raster basemaps
  anchor nothing.
* SEEDED CATALOG: the registry, the catalog API, and every basemap row's
  anchors against the style it serves.
* MIGRATION: a catalog seeded by the previous code moves in one run and
  the next run writes nothing; hand-edited styles change their slot and
  nothing else; the seed gate refuses an anchor its document lacks.
* API VERSIONING: additive — a pinned client receives the same payload.

Database tests are grouped: every ``map_seed`` run costs ~30 s.
"""

from __future__ import annotations

import io
import json
from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest

from django.core.cache import cache
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext

from server.apps.apiversions import registry
from server.apps.basemaps import seed_lib as lib
from server.apps.basemaps.management.commands import map_seed
from server.apps.basemaps.management.commands.map_seed import (
    LAYERS,
    SLOTS,
    anchor_shape_problems,
    anchor_target_problems,
)
from server.apps.basemaps.models import MapLayer, MapSlot

FIXTURES = Path(lib.__file__).resolve().parent / "fixtures"
SNAPSHOTS = FIXTURES / "style_layers"

#: The slot registry, bottom to top.
SLOT_ORDER = [("background", 0), ("routes", 1), ("places", 2), ("ways", 3)]

#: Slot and display order of every overlay — the decision table (the
#: display order is unchanged: it sorts the menu, not the map).
OVERLAY_SLOTS: dict[str, tuple[str, int]] = {
    "huts": ("places", 0),
    "accommodations": ("places", 1),
    "transport-stops": ("places", 2),
    "ch.swisstopo.swisstlm3d-wanderwege": ("routes", 3),
    "mtb": ("routes", 4),
    "cycling": ("routes", 5),
    "slopes": ("routes", 6),
    "ch.swisstopo-karto.skitouren": ("routes", 7),
    "ch.swisstopo.schneeschuhwandern": ("routes", 8),
    "ch.swisstopo.hangneigung-ueber_30": ("background", 9),
    "wildruhe_und_jagdbann": ("background", 10),
    "ch.bafu.alpweiden-herdenschutzhunde": ("background", 11),
    "restaurant": ("places", 12),
    "health_and_emergency": ("places", 13),
    "outdoor_services": ("places", 14),
    "groceries": ("places", 15),
    "shopping": ("places", 16),
    "tourism": ("places", 17),
    "services": ("places", 18),
    "finance": ("places", 19),
    "utilities": ("places", 20),
    "automotive": ("places", 21),
}

#: The three Maptoolkit-derived basemaps (the product pair and the
#: upstream reference) share their layer ids.
MTK_ANCHORS: dict[str, dict[str, str]] = {
    "background": {"before": "relief_contour_shadow"},
    "routes": {"before": "relief_contour_multicolored_label"},
    "places": {"before": "place_peak_label_rank_3"},
    "ways": {"before": "place_peak_label_rank_3"},
}

#: The wodore vector basemaps that compose the passive presence (plus the
#: MTK upstream reference, which shares their anchors): the overlay
#: placement rule below is pinned on their inline documents.
VILLAGE_BAND_BASEMAPS = (
    "wd-outdoor-base-mtk-hill",
    "wd-outdoor-base-mtk",
    "mtk-outdoor",
)

#: One anchor per slot of every vector basemap. The upstream reference
#: numbers buildings (``building_num_label``) below the contour labels —
#: routes go under those numbers there too.
BASEMAP_ANCHORS: dict[str, dict[str, dict[str, str]]] = {
    "wd-outdoor-base-mtk-hill": MTK_ANCHORS,
    "wd-outdoor-base-mtk": MTK_ANCHORS,
    "mtk-outdoor": {**MTK_ANCHORS, "routes": {"before": "building_num_label"}},
    "wd-outdoor-base-ofm-hill": {
        "background": {"before": "hillshade"},
        "routes": {"before": "highway-name-path"},
        "places": {"before": "peak-rank1"},
        "ways": {"before": "peak-rank1"},
    },
    "world-satellite-hybrid": {
        "background": {"before": "road_motorway_link_casing"},
        "routes": {"before": "waterway_line_label"},
        "places": {"before": "label_country_3"},
        "ways": {"before": "label_country_3"},
    },
    "ch-swisstopo-light": {
        "background": {"before": "tunnel_public_transport"},
        "routes": {"before": "contour_line_pt"},
        "places": {"before": "place_other"},
        "ways": {"before": "place_other"},
    },
    "maptiler-hybrid": {
        "background": {"before": "Tunnel"},
        "routes": {"before": "Road labels"},
        "places": {"before": "Place labels"},
        "ways": {"before": "Place labels"},
    },
    "openfreemap-liberty": {
        "background": {"before": "aeroway_runway"},
        "routes": {"before": "waterway_line_label"},
        "places": {"before": "label_village"},
        "ways": {"before": "label_village"},
    },
}

#: Raster basemaps anchor nothing — there is no basemap layer to render
#: below; overlays stack on top in slot order. (The low raster twin of
#: ``ch-swisstopo-light`` belongs here too.)
RASTER_BASEMAPS = ("world-topo", "ch-swisstopo-full", "mapy-outdoor")

#: Basemaps whose style is an external ``style_url``: their anchors are
#: verified against the committed layer snapshots.
EXTERNAL_BASEMAPS = ("ch-swisstopo-light", "maptiler-hybrid", "openfreemap-liberty")

#: Basemaps the catalog leaves out on a deployment without their key
#: (``{{env:…}}`` tokens the registry cannot resolve) — the test database
#: has none, so the API assertions skip them; the ROW assertions do not.
GATED_BASEMAPS = ("maptiler-hybrid", "mapy-outdoor")

#: The catalog the PREVIOUS seed wrote (staging, 2026-12-10): two slots,
#: every non-area overlay in ``ways`` (order 1), and anchors on five
#: basemap rows only — two of the swisstopo ids existing in no released
#: style.
PREVIOUS_WAYS: dict[str, Any] = {
    "label": "Ways (line/symbol overlays)",
    "order": 1,
}
PREVIOUS_ANCHORS: dict[str, dict[str, dict[str, str]]] = {
    "wd-outdoor-base-mtk-hill": {
        "routes": {"before": "road_path_oneway_symbol"},
        "places": {"before": "place_point_label_rank_2"},
    },
    "wd-outdoor-base-mtk": {
        "routes": {"before": "road_path_oneway_symbol"},
        "places": {"before": "place_point_label_rank_2"},
    },
    "wd-outdoor-base-ofm-hill": {"routes": {"before": "highway-name-path"}},
    "ch-swisstopo-light": {
        "ways": {"before": "Other place labels"},
        "background": {"before": "Building line"},
    },
    "maptiler-hybrid": {
        "ways": {"before": "Tunnel"},
        "background": {"before": "State labels"},
    },
}

Row = tuple[dict[str, Any], dict[str, Any]]


# ── Seed definitions ──────────────────────────────────────────────────


def _rows() -> list[Row]:
    """``(variant, parent)`` of every row the seed writes — the pairs
    ``Command.handle`` plans."""
    return [
        (variant, definition)
        for definition in LAYERS
        for variant in (definition, *definition.get("variants", []))
    ]


def _basemap_rows() -> list[Row]:
    return [row for row in _rows() if row[1]["role"] == MapLayer.Role.basemap]


def _anchors(row: Row) -> dict[str, Any] | None:
    """The anchors a row definition carries (a variant's own, else the parent's)."""
    variant, parent = row
    return variant.get("anchors", parent.get("anchors"))


def _document(row: Row) -> dict[str, Any] | None:
    """The inline document of a row definition (``None`` for an external
    ``style_url``) — the seed's own style-source rule."""
    variant, parent = row
    own = any(key in variant for key in ("style", "style_url", "style_template"))
    style = (variant if own else parent).get("style")
    return style if isinstance(style, dict) else None


def _inline_layers(row: Row) -> list[dict[str, Any]]:
    document = _document(row)
    assert document is not None, "the row has no inline document"
    return document["layers"]


def _raster(document: dict[str, Any]) -> bool:
    """A style of raster layers only (nothing to anchor below)."""
    return all(
        layer.get("type") in ("raster", "background") for layer in document["layers"]
    )


def _snapshot(slug: str) -> list[dict[str, str]]:
    """The committed layer snapshot of an external basemap style."""
    path = SNAPSHOTS / f"{slug}.json"
    assert path.is_file(), f"no layer snapshot for external basemap {slug!r}"
    return json.loads(path.read_text())["layers"]


def _ids(layers: list[dict[str, Any]]) -> list[str]:
    return [str(layer.get("id")) for layer in layers]


def _label(layer: dict[str, Any]) -> bool:
    """A symbol layer carrying text (snapshots carry the type only)."""
    return layer.get("type") == "symbol" and (
        "layout" not in layer or "text-field" in (layer.get("layout") or {})
    )


class TestSeedDefinitions:
    """The slot registry and the anchors, slot and order of every row —
    straight from ``map_seed`` (no database)."""

    def test_slots_stack_background_routes_places_ways(self) -> None:
        order = [
            (slot["slug"], slot["order"])
            for slot in sorted(SLOTS, key=lambda slot: slot["order"])
        ]
        assert order == SLOT_ORDER
        assert map_seed.SLOT_SLUGS == tuple(slug for slug, _ in SLOT_ORDER)

    def test_every_overlay_sits_in_its_slot_at_its_order(self) -> None:
        overlays = {
            parent["slug"]: parent
            for parent in LAYERS
            if parent["role"] == MapLayer.Role.overlay
        }
        assert set(overlays) == set(OVERLAY_SLOTS)
        for slug, (slot, order) in OVERLAY_SLOTS.items():
            parent = overlays[slug]
            assert parent["slot"] == slot, slug
            assert parent["order"] == order, slug
            # a profile twin rides its parent's slot and order
            for variant in parent.get("variants", []):
                assert "slot" not in variant and "order" not in variant, slug
        # the reserve stays empty, and a presence never takes a slot
        assert all(parent.get("slot") != "ways" for parent in overlays.values())
        presences = [
            parent for parent in LAYERS if parent["role"] == MapLayer.Role.presence
        ]
        assert presences and all("slot" not in parent for parent in presences)

    @pytest.mark.parametrize("slug", VILLAGE_BAND_BASEMAPS)
    def test_the_places_anchor_sits_above_the_village_labels(self, slug: str) -> None:
        """Owner 2026-12-27 (the groceries "empty band" at Eyholz z12): an
        overlay the user turned on must not be culled by a village or
        hamlet name — cities (ranks 1–2) and every peak label still win
        (the 2026-11-23 rule), the passive presence still yields to the
        villages. The client resolves the ``places`` anchor no higher than
        the FIRST keeper layer in style order (``resolveOverlayAnchor``
        caps at the keeper band), so the anchor ID cannot lift an overlay
        above village labels that are listed below that keeper — the
        AUTHORED documents must list every keeper above them: the anchor
        IS the first keeper and lies above every village label; the
        presence cap (``presence_cap_index``) is the first village label;
        nothing but the village labels sits between the two."""
        row = next(r for r in _basemap_rows() if r[1]["slug"] == slug)
        layers = _inline_layers(row)
        ids = _ids(layers)
        anchor = (_anchors(row) or {})["places"]["before"]
        keeper = lib.keeper_label_index(layers)
        cap = lib.presence_cap_index(layers)
        assert keeper is not None and cap is not None, slug
        assert ids[keeper] == anchor, slug
        villages = [
            index
            for index, layer_id in enumerate(ids)
            if layer_id.startswith(lib.VILLAGE_LABEL_PREFIXES)
        ]
        keepers = [
            index
            for index, layer_id in enumerate(ids)
            if layer_id.startswith(lib.KEEPER_LABEL_PREFIXES)
        ]
        assert villages and keepers, slug
        assert max(villages) < min(keepers), slug  # every keeper above every village
        assert cap == min(villages), slug
        assert ids[cap:keeper] == [ids[index] for index in villages], slug

    def test_the_fallback_keeps_its_villages_above_the_overlays(self) -> None:
        """The OpenFreeMap fallback is not rank-split (its ``village``
        class has no cut): its anchor ``peak-rank1`` is the first keeper
        in style order and lies BELOW every village label — overlays and
        presence both stay under the villages there, as before (advisor
        2026-12-27: the displacement rule is an MTK-data decision)."""
        row = next(
            r for r in _basemap_rows() if r[1]["slug"] == "wd-outdoor-base-ofm-hill"
        )
        layers = _inline_layers(row)
        ids = _ids(layers)
        anchor = (_anchors(row) or {})["places"]["before"]
        keeper = lib.keeper_label_index(layers)
        assert keeper is not None and ids[keeper] == anchor == "peak-rank1"
        assert not any(
            layer_id.startswith(lib.VILLAGE_LABEL_PREFIXES) for layer_id in ids
        )
        assert keeper < ids.index("label_village")
        assert lib.presence_cap_index(layers) == keeper

    def test_every_vector_basemap_anchors_every_slot_in_its_own_style(self) -> None:
        """One anchor per slot on every vector basemap, each naming a
        layer of THAT style; raster basemaps none."""
        seen: set[str] = set()
        for row in _basemap_rows():
            variant, parent = row
            slug = parent["slug"]
            seen.add(slug)
            anchors = _anchors(row)
            document = _document(row)
            layers: list[dict[str, Any]]
            if document is None:
                assert slug in EXTERNAL_BASEMAPS, slug
                layers = _snapshot(slug)
            elif _raster(document):
                assert anchors is None, (slug, variant.get("spec"))
                assert slug in RASTER_BASEMAPS or variant.get("spec") == (
                    MapLayer.Spec.low
                ), slug
                continue
            else:
                layers = document["layers"]
            assert anchors is not None, slug
            assert anchors == BASEMAP_ANCHORS[slug], (slug, variant.get("spec"))
            assert anchor_shape_problems(anchors) == [], slug
            assert anchor_target_problems(anchors, _ids(layers)) == [], slug
            self._assert_stack(slug, anchors, layers)
        assert seen == set(BASEMAP_ANCHORS) | set(RASTER_BASEMAPS)

    @staticmethod
    def _assert_stack(
        slug: str, anchors: dict[str, Any], layers: list[dict[str, Any]]
    ) -> None:
        """The four anchors sit at increasing depth of one style —
        areas under routes under places (the reserve shares the places
        band); the three upper anchors are label layers, so routes render
        under every label and places under the main ones."""
        ids = _ids(layers)
        by_id = {str(layer.get("id")): layer for layer in layers}
        at = {slot: ids.index(anchors[slot]["before"]) for slot in map_seed.SLOT_SLUGS}
        assert at["background"] < at["routes"] < at["places"] <= at["ways"], slug
        for slot in ("routes", "places", "ways"):
            assert _label(by_id[anchors[slot]["before"]]), (slug, slot)
        assert not _label(by_id[anchors["background"]["before"]]), slug

    def test_the_snapshots_cover_the_external_basemaps_and_their_urls(self) -> None:
        assert {path.stem for path in SNAPSHOTS.glob("*.json")} == set(
            EXTERNAL_BASEMAPS
        )
        for row in _basemap_rows():
            variant, parent = row
            if _document(row) is None:
                snapshot = json.loads(
                    (SNAPSHOTS / f"{parent['slug']}.json").read_text()
                )
                # a changed upstream URL is the reminder to re-record
                expected = (variant if "style_url" in variant else parent)["style_url"]
                assert snapshot["style_url"] == expected, parent["slug"]

    def test_routes_sit_above_the_roads_and_under_every_label(self) -> None:
        """The product basemaps: every road, bridge and building layer is
        BELOW the routes anchor (cycling and MTB routes run ON roads —
        under the road fill they vanish) and every text label at or above
        it; the icon band is the keeper band, where the passive presence
        is composed."""
        for slug in ("wd-outdoor-base-mtk-hill", "wd-outdoor-base-mtk", "mtk-outdoor"):
            row = next(row for row in _basemap_rows() if row[1]["slug"] == slug)
            layers = _inline_layers(row)
            ids = _ids(layers)
            routes = ids.index(BASEMAP_ANCHORS[slug]["routes"]["before"])
            ways = [
                index
                for index, layer in enumerate(layers)
                if layer.get("type") != "symbol"
                and str(layer.get("id")).startswith(("road_", "building_"))
            ]
            assert ways and max(ways) < routes, slug
            labels = [
                index
                for index, layer in enumerate(layers)
                if "text-field" in (layer.get("layout") or {})
            ]
            assert labels and min(labels) >= routes, slug
            keeper = lib.keeper_label_index(layers)
            assert keeper is not None
            assert ids[keeper] == MTK_ANCHORS["places"]["before"]

    def test_the_fallback_keeps_its_street_name_anchor(self) -> None:
        """PR #508's routes anchor on the OpenFreeMap fallback, unchanged:
        above the streets, trails and bridges, above the water names, under
        the street names; its icon band is the fixture's raised peak band
        (``keeper_label_index``)."""
        row = next(
            row
            for row in _basemap_rows()
            if row[1]["slug"] == "wd-outdoor-base-ofm-hill"
        )
        layers = _inline_layers(row)
        ids = _ids(layers)
        anchors = BASEMAP_ANCHORS["wd-outdoor-base-ofm-hill"]
        routes = ids.index(anchors["routes"]["before"])
        streets = [
            index
            for index, layer in enumerate(layers)
            if layer.get("type") != "symbol"
            and str(layer.get("id")).startswith(("road_", "bridge_", "trail-"))
        ]
        assert streets and max(streets) < routes
        assert ids.index("water_name_line_label") < routes  # the water names yield
        assert routes < ids.index("highway-name-major")  # the street names stay
        keeper = lib.keeper_label_index(layers)
        assert keeper is not None
        assert ids[keeper] == anchors["places"]["before"]


class TestAnchorHelpers:
    def test_shape_requires_every_slot_as_a_before_mapping(self) -> None:
        assert anchor_shape_problems(None) == []
        good = {slug: {"before": "layer"} for slug in map_seed.SLOT_SLUGS}
        assert anchor_shape_problems(good) == []
        partial = {  # the pre-fix shape: routes and places only
            "routes": {"before": "layer"},
            "labels": {"before": "other"},
            "ways": {"after": "layer"},
        }
        problems = anchor_shape_problems(partial)
        assert "no anchor for slot(s) background, places" in problems
        assert "anchor key(s) outside the slot registry: labels" in problems
        assert (
            "ways: the anchor must be {'before': '<layer id>'}, got {'after': 'layer'}"
            in problems
        )
        assert anchor_shape_problems(["routes"]) == [
            "anchors must be an object keyed by slot, or null"
        ]

    def test_targets_name_the_missing_layers_only(self) -> None:
        anchors = {slug: {"before": slug} for slug in map_seed.SLOT_SLUGS}
        assert anchor_target_problems(anchors, list(map_seed.SLOT_SLUGS)) == []
        assert anchor_target_problems(anchors, ["background", "ways"]) == [
            "routes: anchor layer 'routes' is not a layer of this basemap's style",
            "places: anchor layer 'places' is not a layer of this basemap's style",
        ]
        assert anchor_target_problems(None, []) == []


# ── Seeded catalog ────────────────────────────────────────────────────


def _seed(**options: Any) -> str:
    """Run ``map_seed``; return its stdout."""
    out = io.StringIO()
    call_command("map_seed", stdout=out, **options)
    return out.getvalue()


def _row(slug: str, spec: str = "medium", profile: str = "full") -> MapLayer:
    return MapLayer.objects.get(slug=slug, spec=spec, profile=profile)


def _entries(query: str = "") -> dict[str, dict[str, Any]]:
    response = Client().get(f"/v1/map/layers{query}")
    assert response.status_code == 200
    payload: dict[str, Any] = response.json()
    return {entry["slug"]: entry for entry in payload["data"]}


def _slot_rows() -> list[tuple[str, int]]:
    return list(MapSlot.objects.order_by("order", "slug").values_list("slug", "order"))


def _assert_the_moved_catalog() -> None:
    """The catalog after the move: the registry, every overlay row's slot
    (profile twins included), every basemap row's anchors."""
    assert _slot_rows() == SLOT_ORDER
    for row in MapLayer.objects.filter(role=MapLayer.Role.overlay).select_related(
        "slot"
    ):
        assert row.slot is not None
        assert row.slot.slug == OVERLAY_SLOTS[row.slug][0], str(row)
        assert row.order == OVERLAY_SLOTS[row.slug][1], row.slug
    for row in MapLayer.objects.filter(role=MapLayer.Role.presence):
        assert row.slot is None, row.slug
    for row in MapLayer.objects.filter(role=MapLayer.Role.basemap):
        expected = BASEMAP_ANCHORS.get(row.slug)
        if row.slug == "ch-swisstopo-light" and row.spec == MapLayer.Spec.low:
            expected = None  # the raster twin
        assert row.anchors == expected, str(row)


def _styles() -> list[tuple[Any, ...]]:
    """The style content and ownership marker of every layer row."""
    return list(
        MapLayer.objects.order_by("pk").values_list(
            "pk",
            "slug",
            "spec",
            "profile",
            "style",
            "style_bindings",
            "style_url",
            "style_template_id",
            "seed_digest",
        )
    )


def _catalog_state() -> dict[str, list[tuple[Any, ...]]]:
    """Every seed-owned value of the rows the no-op rule protects."""
    return {
        "slots": list(
            MapSlot.objects.order_by("pk").values_list(
                "pk", "slug", "modified", "order"
            )
        ),
        "layers": list(
            MapLayer.objects.order_by("pk").values_list(
                "pk",
                "slug",
                "spec",
                "profile",
                "modified",
                "slot_id",
                "order",
                "anchors",
                "style",
                "style_bindings",
                "seed_digest",
            )
        ),
    }


def _writes(queries: list[dict[str, str]]) -> list[str]:
    """INSERT/UPDATE/DELETE statements on the seed-written tables."""
    return [
        sql
        for query in queries
        if any(
            table in (sql := query["sql"])
            for table in (
                'basemaps_maplayer"',
                'basemaps_mapslot"',
                "basemaps_mapstyletemplate",
            )
        )
        if sql.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE"))
    ]


def _hand_edit(document: dict[str, Any]) -> dict[str, Any]:
    """A style as an admin hand-edits it: content the seed never writes."""
    edited = deepcopy(document)
    edited["metadata"] = {**(edited.get("metadata") or {}), "wd:hand_edit": True}
    return edited


def _downgrade_to_the_previous_catalog() -> None:
    """Put a seeded catalog back into the state the previous seed left
    behind (``PREVIOUS_WAYS``/``PREVIOUS_ANCHORS``) — two slots, every
    non-area overlay in ``ways``, the old anchors. Styles untouched."""
    ways = MapSlot.objects.get(slug="ways")
    overlays = MapLayer.objects.filter(role=MapLayer.Role.overlay)
    overlay_rows = sum(
        1 + len(parent.get("variants", []))
        for parent in LAYERS
        if parent["role"] == MapLayer.Role.overlay
    )
    assert overlays.count() == overlay_rows
    overlays.exclude(slot__slug="background").update(slot=ways)
    MapSlot.objects.filter(slug__in=("routes", "places")).delete()
    MapSlot.objects.filter(slug="ways").update(**PREVIOUS_WAYS)
    for row in MapLayer.objects.filter(role=MapLayer.Role.basemap):
        MapLayer.objects.filter(pk=row.pk).update(
            anchors=PREVIOUS_ANCHORS.get(row.slug)
        )
    assert _slot_rows() == [("background", 0), ("ways", 1)]
    assert set(overlays.values_list("slot__slug", flat=True)) == {
        "background",
        "ways",
    }


@pytest.mark.django_db
class TestSeededCatalog:
    def test_registry_catalog_anchors_and_pinned_clients(self) -> None:
        """A fresh seed: the four slots, the overlay slots in the API, one
        valid anchor set per basemap row against the style it serves —
        and a client pinned to the previous API version receives the same
        payload (the change is additive: ``slot`` values and slot rows are
        catalog data in schema-free map payloads, and no downgrade is
        registered for the map endpoints)."""
        _seed()
        # the style tokens compared below fold TTL-memoized inputs (asset
        # versions, the registry epoch) that can outlive a previous test
        cache.clear()
        assert _slot_rows() == SLOT_ORDER
        _assert_the_moved_catalog()

        response = Client().get("/v1/map/slots")
        assert response.status_code == 200
        payload: dict[str, Any] = response.json()
        assert payload["count"] == 4
        assert [entry["slug"] for entry in payload["data"]] == [
            slug for slug, _ in SLOT_ORDER
        ]
        assert [entry["order"] for entry in payload["data"]] == [
            order for _, order in SLOT_ORDER
        ]

        entries = _entries("?spec=high")
        for slug, (slot, order) in OVERLAY_SLOTS.items():
            assert entries[slug]["slot"] == slot, slug
            assert entries[slug]["order"] == order, slug
        for slug in (*BASEMAP_ANCHORS, *RASTER_BASEMAPS):
            if slug in GATED_BASEMAPS:
                continue  # their anchors are checked per ROW below
            assert entries[slug]["anchors"] == BASEMAP_ANCHORS.get(slug), slug

        for row in MapLayer.objects.filter(role=MapLayer.Role.basemap).order_by(
            "slug", "spec", "profile"
        ):
            if row.style_url:
                layers: list[dict[str, Any]] = _snapshot(row.slug)
            else:
                assert row.style is not None
                if _raster(row.style):
                    assert row.anchors is None, str(row)
                    continue
                served = Client().get(
                    f"/v1/map/styles/{row.slug}.json"
                    f"?spec={row.spec}&profile={row.profile}"
                )
                assert served.status_code == 200, str(row)
                layers = served.json()["layers"]
            assert anchor_target_problems(row.anchors, _ids(layers)) == [], str(row)

        pinned = {"Api-Version": "2026-10-02"}
        for url in (
            "/v1/map/slots",
            "/v1/map/layers?spec=high",
            "/v1/map/layers/huts",
            "/v1/map/layers/ch.swisstopo-karto.skitouren",
        ):
            latest, old = Client().get(url), Client().get(url, headers=pinned)
            assert latest.status_code == old.status_code == 200, url
            assert old.json() == latest.json(), url
        assert Client().get("/v1/map/layers/huts").json()["slot"] == "places"
        for change in registry.REGISTRY:
            assert not {"map-layers", "map-layer-detail", "map-slots"} & set(
                change.responses
            )

    def test_a_catalog_seeded_by_the_previous_code_moves_once(self) -> None:
        """The converting run: slots created, overlays moved, anchors
        rewritten — style content untouched — and the next run writes
        nothing at all."""
        _seed()
        _downgrade_to_the_previous_catalog()
        styles_before = _styles()

        out = _seed()

        _assert_the_moved_catalog()
        assert _styles() == styles_before
        assert "Seed complete: 0 created" in out
        assert "0 customized, 0 detached, 0 reclaimed" in out
        assert "anchor(s) name layers" not in out
        entries = _entries("?spec=high")
        assert entries["huts"]["slot"] == "places"
        assert entries["mtb"]["slot"] == "routes"
        assert entries["wd-outdoor-base-mtk-hill"]["anchors"] == MTK_ANCHORS

        before = _catalog_state()
        with CaptureQueriesContext(connection) as queries:
            again = _seed()
        assert _writes(queries.captured_queries) == []
        assert _catalog_state() == before
        assert "Seed complete: 0 created, 0 updated" in again

    def test_hand_edited_styles_change_slot_and_nothing_else(self) -> None:
        """Style content stays with its owner (design D7): a hand-edited
        overlay moves to its new slot with its style, bindings and digest
        untouched and is reported customized; a hand-edited basemap gets
        the seed's anchors and is REPORTED when its stored style lacks an
        anchor layer — never refused."""
        _seed()
        huts = _row("huts")
        ski = _row("ch.swisstopo-karto.skitouren", profile="subset")
        mtk = _row("wd-outdoor-base-mtk-hill", spec="high")
        assert huts.style is not None and ski.style is not None
        assert mtk.style is not None
        edited_huts, edited_ski = _hand_edit(huts.style), _hand_edit(ski.style)
        # a hand edit that removes the new routes anchor's layer
        trimmed = dict(mtk.style)
        trimmed["layers"] = [
            layer
            for layer in mtk.style["layers"]
            if layer["id"] != MTK_ANCHORS["routes"]["before"]
        ]
        MapLayer.objects.filter(pk=huts.pk).update(style=edited_huts)
        MapLayer.objects.filter(pk=ski.pk).update(style=edited_ski)
        MapLayer.objects.filter(pk=mtk.pk).update(style=trimmed)
        mtk.refresh_from_db()
        assert mtk.seed_state() == "customized"
        _downgrade_to_the_previous_catalog()

        out = _seed()

        for row, edited, slot in (
            (_row("huts"), edited_huts, "places"),
            (
                _row("ch.swisstopo-karto.skitouren", profile="subset"),
                edited_ski,
                "routes",
            ),
        ):
            assert row.slot is not None and row.slot.slug == slot
            assert row.style == edited
            assert row.seed_state() == "customized"
        assert "customized — left untouched: huts [medium/full]" in out
        assert (
            "customized — left untouched: ch.swisstopo-karto.skitouren [medium/subset]"
            in out
        )
        mtk = _row("wd-outdoor-base-mtk-hill", spec="high")
        assert mtk.style == trimmed  # the seed did not put the layer back
        assert mtk.anchors == MTK_ANCHORS  # the anchors are seed-owned data
        assert (
            "⚠ wd-outdoor-base-mtk-hill [high/full]: anchor(s) name layers the stored "
            "(hand-edited) style lacks — routes: anchor layer "
            "'relief_contour_multicolored_label' is not a layer of this basemap's style "
            "— the row keeps its style; map_seed --force-styles reclaims it"
        ) in out
        # every other overlay moved all the same
        mtb = _row("mtb", profile="subset")
        assert mtb.slot is not None and mtb.slot.slug == "routes"

    def test_the_gate_refuses_an_anchor_its_document_lacks(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A seed definition whose anchor names a layer its style lacks,
        or that anchors only some slots (the pre-fix shape), aborts the
        command before any layer row is written."""
        entry = next(e for e in map_seed.LAYERS if e["slug"] == "wd-outdoor-base-mtk")
        complete = dict(entry["anchors"])
        renamed = {**complete, "routes": {"before": "relief_contour_label_renamed"}}
        monkeypatch.setitem(entry, "anchors", renamed)
        with pytest.raises(
            CommandError,
            match=(
                r"(?s)seed gate failed.*wd-outdoor-base-mtk \[high/full\]: routes: "
                r"anchor layer 'relief_contour_label_renamed' is not a layer of this "
                r"basemap's style"
            ),
        ):
            _seed()
        assert not MapLayer.objects.exists()

        partial = {"routes": complete["routes"], "places": complete["places"]}
        monkeypatch.setitem(entry, "anchors", partial)
        with pytest.raises(
            CommandError,
            match=r"(?s)wd-outdoor-base-mtk \[high/full\]: no anchor for slot\(s\) background, ways",
        ):
            _seed()
        assert not MapLayer.objects.exists()
