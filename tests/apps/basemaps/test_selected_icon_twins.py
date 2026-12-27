"""Selection plates and their icon twins — the ``wd:selected_twins`` contract.

MapLibre draws layers in style order and has no per-feature z-index, so
the frontend raises a SELECTED place to the top of the style as two
layers: its selection plate (a ``*-selected`` circle) and the plate's
"icon twin" — the icon layer's declutter-proof redraw (allow-overlap +
ignore-placement), filtered to nothing until the click names the place.
A plate without a twin cannot be raised (the disc would cover the icon),
so every plate the seed defines has one, and every document that carries
twins lists them in ``metadata["wd:selected_twins"]`` — the table the
frontend reads instead of guessing twins by suffix.

One sweep runs over every document the CI dump writes (the served shape:
comments stripped, parameters resolved, basemaps composed), so the
contract is checked on what production serves — overlays, presence
blocks and the composed basemaps alike:

* every ``*-selected*`` plate has its ``<plate>-icon`` twin (an explicit
  allow-list names the ones that deliberately have none — empty);
* the manifest lists every twin, in document order, and each entry's
  ``plate`` / ``twin`` / ``icons`` layers exist; each entry's ``filter``
  is the icon layer's filter without every zoom-dependent clause (what a
  prepared twin admits — a selected place keeps its icon below its band's
  floor or gate; the transit floors are ``zoom >= n`` clauses, which a
  client stripping only ``step`` gates kept);
* the twin mirrors its icon layer: same source and source-layer, same
  effective zoom range (as its plate too), the same ``icon-image`` and
  the same ``icon-size`` AT COUNT 1 (the #617 lesson — the amenity
  template's twin carries the cluster ladder, whose count scale is the
  identity for the one raw place the filter names), plus the two
  placement flags and no text;
* the filter matches nothing on the source's id property — the property
  the source ``promoteId``s: ``onestop_id`` for the transitland sources,
  ``slug`` everywhere else;
* the paint is the icon's ``icon-color`` and halo ladder under a fixed
  white, unblurred halo and never recolors on hover (no ``feature-state``);
* the twin sits right after its plate.
"""

from __future__ import annotations

import io
import itertools
import json
import math
from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest

from django.core.management import call_command
from django.test import Client

from server.apps.basemaps import binding
from server.apps.basemaps import seed_lib as lib
from server.apps.basemaps.management.commands.dump_map_styles import (
    Command as DumpCommand,
)
from server.apps.basemaps.management.commands.dump_map_styles import _presence_blocks
from server.apps.basemaps.management.commands.map_seed import LAYERS, _fixture_style
from server.apps.basemaps.resolution import resolve_tokens, strip_style_comments

AMENITY = tuple(lib.AMENITY_OVERLAYS)
PRESENCE_FAMILIES = lib.POI_PRESENCE_FAMILIES
SUFFIX = lib.SELECTED_ICON_SUFFIX
KEY = lib.SELECTED_TWINS_METADATA_KEY

#: Every selection twin the seed defines: twin id → (plate, mirrored icon
#: layer, id property). THE list the frontend consumes through the
#: manifest — pinned verbatim, so a change is a deliberate contract
#: change on both sides (``test_the_seed_defines_exactly_these_twins``).
EXPECTED_TWINS: dict[str, tuple[str, str, str]] = {
    # the huts overlay
    "wd-huts-selected-icon": ("wd-huts-selected", "wd-huts", "slug"),
    # the accommodations overlay
    "wd-accommodations-selected-icon": (
        "wd-accommodations-selected",
        "wd-accommodations",
        "slug",
    ),
    # the ten amenity overlays (template-bound: ``wd-<subtree>``)
    **{
        f"wd-{subtree}-selected-icon": (
            f"wd-{subtree}-selected",
            f"wd-{subtree}",
            "slug",
        )
        for subtree in AMENITY
    },
    # the transport overlay — one per zoom band, on the Transitland key
    "transport-stops-selected-icon": (
        "transport-stops-selected",
        "transport-stops-icons",
        "onestop_id",
    ),
    "transport-stops-selected-detail-icon": (
        "transport-stops-selected-detail",
        "transport-stops-icons-detail",
        "onestop_id",
    ),
    # the five basemap presence blocks
    "wd-basemap-accommodations-selected-icon": (
        "wd-basemap-accommodations-selected",
        "wd-basemap-accommodations-icons",
        "slug",
    ),
    **{
        f"wd-basemap-{family}-selected-icon": (
            f"wd-basemap-{family}-selected",
            f"wd-basemap-{family}-icons",
            "slug",
        )
        for family in PRESENCE_FAMILIES
    },
    # … the POI families' second (minor) band and the transit stops
    **{
        f"wd-basemap-{family}-minor-selected-icon": (
            f"wd-basemap-{family}-minor-selected",
            f"wd-basemap-{family}-minor-icons",
            "slug",
        )
        for family in PRESENCE_FAMILIES
    },
    "wd-basemap-transit-stops-selected-icon": (
        "wd-basemap-transit-stops-selected",
        "wd-basemap-transit-stops",
        "onestop_id",
    ),
    "wd-basemap-transit-stations-selected-icon": (
        "wd-basemap-transit-stations-selected",
        "wd-basemap-transit-stations",
        "onestop_id",
    ),
    "wd-basemap-transit-stations-other-selected-icon": (
        "wd-basemap-transit-stations-other-selected",
        "wd-basemap-transit-stations-other",
        "onestop_id",
    ),
    # the plain rail/metro halts (their own band since 2026-12-27)
    "wd-basemap-transit-stations-halts-selected-icon": (
        "wd-basemap-transit-stations-halts-selected",
        "wd-basemap-transit-stations-halts",
        "onestop_id",
    ),
}

#: Selection plates deliberately WITHOUT an icon twin. Empty: every plate
#: the seed defines is raisable. (A plate listed here stays where its
#: document puts it — the ring in the layer's own position.)
PLATES_WITHOUT_TWIN: frozenset[str] = frozenset()

TWIN_LAYOUT_KEYS = frozenset(
    {"icon-image", "icon-size", "icon-allow-overlap", "icon-ignore-placement"}
)
TWIN_PAINT_KEYS = frozenset(
    {
        "icon-color",
        "icon-halo-color",
        "icon-halo-width",
        "icon-halo-blur",
        "icon-opacity",
    }
)


# ── helpers ────────────────────────────────────────────────────────────


def _bound(subtree: str, profile: str = "full") -> dict[str, Any]:
    """The ``poi-overlay`` template bound for one subtree with its seeded
    bindings, parameters resolved to the seed default — what the row
    serves (the ``test_amenity_overlays`` shape)."""
    spec = lib.AMENITY_OVERLAYS[subtree]
    key = (lib.POI_OVERLAY_TEMPLATE, profile)
    values = binding.effective_values(
        lib.STYLE_TEMPLATE_SCHEMAS[key],
        lib.poi_bindings(subtree, profile),
        binding.builtin_binding_values(subtree, float(spec.min_zoom), None),
    )
    document = binding.bind_style(lib.STYLE_TEMPLATES[key], values)
    return resolve_tokens(strip_style_comments(document), {lib.POI_ICON_SCALE_PARAM: 1})


def _bound_presence(family: str) -> dict[str, Any]:
    key = (lib.POI_PRESENCE_TEMPLATE, "full")
    values = binding.effective_values(
        lib.STYLE_TEMPLATE_SCHEMAS[key],
        lib.poi_presence_bindings(family),
        binding.builtin_binding_values(
            f"{family}-presence", float(lib.poi_presence_floor(family)), None
        ),
    )
    return strip_style_comments(binding.bind_style(lib.STYLE_TEMPLATES[key], values))


def _seed_documents() -> dict[str, dict[str, Any]]:
    """The overlay and presence documents as the seed defines them (no
    dump: comments still in, huts parameter token unresolved)."""
    documents: dict[str, dict[str, Any]] = {
        "huts": lib.HUTS_STYLE,
        "accommodations": lib.ACCOMMODATIONS_STYLE,
        "transport-stops": lib.TRANSPORT_STYLE,
        "transport-stops-presence": lib.transport_presence_style(),
        "accommodations-presence": lib.accommodations_presence_style(),
    }
    documents.update({subtree: _bound(subtree) for subtree in AMENITY})
    documents.update(
        {f"{family}-presence": _bound_presence(family) for family in PRESENCE_FAMILIES}
    )
    return documents


def _zoom_range(layer: dict[str, Any], sources: dict[str, Any]) -> tuple[float, float]:
    """A layer's effective zoom range: its own keys, else the source's
    (the source's floor is where its tiles start)."""
    source = sources[layer["source"]]
    return (
        layer.get("minzoom", source.get("minzoom", 0)),
        layer.get("maxzoom", source.get("maxzoom", 24)),
    )


def _evaluate(expression: Any, zoom: float, properties: dict[str, Any]) -> float:
    """The few operators an ``icon-size`` ladder uses: numbers, ``zoom``,
    ``get``, ``*`` and a linear ``interpolate`` (clamped at the outer
    stops) — enough to read a size for one feature."""
    if isinstance(expression, bool):
        msg = f"not a size expression: {expression!r}"
        raise TypeError(msg)
    if isinstance(expression, (int, float)):
        return float(expression)
    if not isinstance(expression, list) or not expression:
        msg = f"not a size expression: {expression!r}"
        raise TypeError(msg)
    op, *args = expression
    if op == "zoom":
        return zoom
    if op == "get":
        value = properties.get(args[0])
        assert isinstance(value, (int, float)), (expression, properties)
        return float(value)
    if op == "*":
        return math.prod(_evaluate(arg, zoom, properties) for arg in args)
    if op == "interpolate":
        assert args[0] == ["linear"], expression
        value = _evaluate(args[1], zoom, properties)
        stops = [
            (
                _evaluate(args[i], zoom, properties),
                _evaluate(args[i + 1], zoom, properties),
            )
            for i in range(2, len(args), 2)
        ]
        if value <= stops[0][0]:
            return stops[0][1]
        for (x0, y0), (x1, y1) in itertools.pairwise(stops):
            if value <= x1:
                return y0 + (y1 - y0) * (value - x0) / (x1 - x0)
        return stops[-1][1]
    msg = f"unsupported operator in a size ladder: {expression!r}"
    raise TypeError(msg)


def _assert_same_size(twin_size: Any, icon_size: Any, where: object) -> None:
    """The twin draws its icon's size for the one place it names (count 1):
    expression-identical, or equal at every zoom once evaluated for a
    raw feature — the amenity twin's count scale is 1.0 there."""
    if twin_size == icon_size:
        return
    for zoom in (z / 2 for z in range(49)):
        properties = {"count": 1}
        assert math.isclose(
            _evaluate(twin_size, zoom, properties),
            _evaluate(icon_size, zoom, properties),
            rel_tol=1e-9,
            abs_tol=1e-9,
        ), (where, zoom)


def _twins_of(document: dict[str, Any]) -> list[dict[str, Any]]:
    """The twin layers of a document: ``<plate>-icon`` symbol layers whose
    plate exists — the structural definition, independent of the manifest."""
    by_id = {layer["id"]: layer for layer in document["layers"]}
    return [
        layer
        for layer in document["layers"]
        if layer["type"] == "symbol"
        and str(layer["id"]).endswith(SUFFIX)
        and by_id.get(str(layer["id"]).removesuffix(SUFFIX), {}).get("type") == "circle"
    ]


def _check_contract(name: str, document: dict[str, Any]) -> None:
    """The whole twin contract on one document (see the module docstring)."""
    by_id = {layer["id"]: layer for layer in document["layers"]}
    assert len(by_id) == len(document["layers"]), (name, "duplicate layer ids")
    sources = document["sources"]
    plates = [
        layer
        for layer in document["layers"]
        if layer["type"] == "circle" and "selected" in layer["id"]
    ]
    twins = _twins_of(document)
    manifest = document.get("metadata", {}).get(KEY)

    # every plate is raisable (or deliberately allow-listed)
    for plate in plates:
        if plate["id"] in PLATES_WITHOUT_TWIN:
            continue
        assert plate["id"] + SUFFIX in by_id, (name, plate["id"], "no twin")

    # the manifest rides exactly the documents that carry twins
    assert (manifest is not None) == bool(twins), (name, "manifest")
    if manifest is None:
        return
    assert [entry["twin"] for entry in manifest] == [twin["id"] for twin in twins], (
        name,
        "manifest order",
    )

    for entry in manifest:
        where = (name, entry.get("twin"))
        assert set(entry) == {"plate", "twin", "icons", "id", "filter"}, where
        assert entry["twin"] in by_id, where
        twin = by_id[entry["twin"]]
        assert entry["plate"] == entry["twin"].removesuffix(SUFFIX), where
        assert entry["plate"] in by_id and entry["icons"] in by_id, where
        plate, icon = by_id[entry["plate"]], by_id[entry["icons"]]
        # the published twin filter: the icon layer's own without every
        # zoom-dependent clause (what a prepared twin admits — a selected
        # place keeps its icon below its band's floor or gate)
        assert entry["filter"] == lib.ungated_filter(icon.get("filter")), where
        assert not lib._has_zoom(entry["filter"]), where
        assert plate["type"] == "circle", where
        assert twin["type"] == "symbol" and icon["type"] == "symbol", where
        assert "icon-image" in icon["layout"], where

        # the id property is the one the source promotes — onestop_id on
        # the transitland sources, slug everywhere else
        promoted = sources[twin["source"]].get("promoteId")
        assert promoted == entry["id"], where
        assert entry["id"] == (
            "onestop_id" if "transitland" in twin["source"] else "slug"
        )
        assert (
            twin["filter"]
            == lib.matches_nothing(entry["id"])
            == [
                "==",
                ["get", entry["id"]],
                "",
            ]
        ), where

        # the twin mirrors its icon layer ...
        assert twin["source"] == icon["source"], where
        assert twin["source-layer"] == icon["source-layer"], where
        # (a raw icon layer may start LATER than its plate and twin: the
        # overlays' raw floor sits above the cluster band the plate also
        # covers — a clustered feature has an empty id and the twin paints
        # it transparent)
        twin_range = _zoom_range(twin, sources)
        icon_range = _zoom_range(icon, sources)
        assert twin_range[0] <= icon_range[0], where
        assert twin_range[1] == icon_range[1], where
        # ... and draws exactly where its plate draws
        assert _zoom_range(twin, sources) == _zoom_range(plate, sources), where
        layout = twin["layout"]
        assert set(layout) == TWIN_LAYOUT_KEYS, where
        assert layout["icon-allow-overlap"] is True, where
        assert layout["icon-ignore-placement"] is True, where
        assert layout["icon-image"] == icon["layout"]["icon-image"], where
        _assert_same_size(layout["icon-size"], icon["layout"]["icon-size"], where)

        # the paint: the icon's color and halo ladder, a fixed white halo,
        # no blur, no hover recolor (no feature-state anywhere)
        paint = twin["paint"]
        assert set(paint) == TWIN_PAINT_KEYS, where
        assert paint["icon-color"] == icon["paint"]["icon-color"], where
        assert paint["icon-halo-color"] == "#ffffff", where
        assert paint["icon-halo-width"] == icon["paint"]["icon-halo-width"], where
        assert paint["icon-halo-blur"] == 0, where
        # an empty id (anonymous cluster the filter lets through) paints
        # transparent — the twin is only ever visible once it is named
        assert paint["icon-opacity"] == [
            "case",
            ["==", ["get", entry["id"]], ""],
            0,
            1,
        ], where
        assert "feature-state" not in json.dumps(twin), where

        # document order: right after its plate
        ids = [layer["id"] for layer in document["layers"]]
        assert ids.index(twin["id"]) == ids.index(plate["id"]) + 1, where


def _entry(twin_id: str, document: dict[str, Any]) -> dict[str, Any]:
    """The manifest entry of ``twin_id`` as the document in hand must
    carry it: the ids — and ``filter``, the ungated filter of the icon
    layer it mirrors in THAT document (:func:`seed_lib.ungated_filter`)."""
    plate, icons, id_property = EXPECTED_TWINS[twin_id]
    by_id = {layer["id"]: layer for layer in document["layers"]}
    return {
        "plate": plate,
        "twin": twin_id,
        "icons": icons,
        "id": id_property,
        "filter": lib.ungated_filter(by_id[icons].get("filter")),
    }


# ── the sweep: every served document ───────────────────────────────────


@pytest.fixture(scope="module")
def dump(tmp_path_factory: pytest.TempPathFactory) -> dict[str, dict[str, Any]]:
    """``dump_map_styles`` without a database: every seed document in its
    served shape (bound, parameter-resolved, comments stripped, the
    presence blocks composed into the basemaps)."""
    out = tmp_path_factory.mktemp("style-dump")
    call_command(DumpCommand(), out=str(out), stdout=io.StringIO())
    return {path.name: json.loads(path.read_text()) for path in out.glob("*.json")}


def test_every_dumped_document_keeps_the_twin_contract(
    dump: dict[str, dict[str, Any]],
) -> None:
    assert len(dump) == 56  # 49 + the seven low-tier presences (2026-12-27)
    with_twins = sorted(name for name, doc in dump.items() if _twins_of(doc))
    for name, document in dump.items():
        _check_contract(name, document)
    # the overlays, the five presence blocks and the composed basemaps
    assert with_twins == sorted(
        [
            "accommodations--medium--full.json",
            "huts--medium--full.json",
            "transport-stops--medium--full.json",
            *(f"{subtree}--medium--full.json" for subtree in AMENITY),
            "accommodations-presence--medium--full.json",
            *(f"{family}-presence--medium--full.json" for family in PRESENCE_FAMILIES),
            "transport-stops-presence--medium--full.json",
            "ch-swisstopo-full--medium--full.json",
            "ch-swisstopo-light--low--full.json",
            "mapy-outdoor--high--full.json",
            "mtk-outdoor--high--full.json",
            "wd-outdoor-base-mtk--high--full.json",
            "wd-outdoor-base-mtk-hill--high--full.json",
            "wd-outdoor-base-ofm-hill--high--full.json",
            "world-satellite-hybrid--high--full.json",
            "world-topo--high--subset.json",
        ]
    )


# ── the seed's own documents ───────────────────────────────────────────


def test_the_seed_defines_exactly_these_twins() -> None:
    """The final list, verbatim: every twin the seed defines with its
    plate, the icon layer it mirrors and its id property — and no other.
    The frontend's follow-up consumes this table through the manifest."""
    found: dict[str, tuple[str, str, str]] = {}
    for name, document in _seed_documents().items():
        for entry in document["metadata"][KEY]:
            found[entry["twin"]] = (entry["plate"], entry["icons"], entry["id"])
    assert found == EXPECTED_TWINS
    assert len(EXPECTED_TWINS) == (
        1 + 1 + len(AMENITY) + 2 + 1 + 2 * len(PRESENCE_FAMILIES) + 4
    )
    # the manifest is the finished layer list read back: every inline
    # document derives it from its own (annotated) twins ...
    inline = {
        "huts": lib.HUTS_STYLE,
        "accommodations": lib.ACCOMMODATIONS_STYLE,
        "transport-stops": lib.TRANSPORT_STYLE,
        "transport-stops-presence": lib.transport_presence_style(),
        "accommodations-presence": lib.accommodations_presence_style(),
    }
    for name, document in inline.items():
        manifest = document["metadata"][KEY]
        assert manifest == lib.selected_twins_manifest(document["layers"]), name
        assert {t["id"] for t in _twins_of(document)} == {
            e["twin"] for e in manifest
        }, name
    # ... and every template from its own — the token ids bind with it
    for key in (
        (lib.POI_OVERLAY_TEMPLATE, "full"),
        (lib.POI_PRESENCE_TEMPLATE, "full"),
    ):
        template = lib.STYLE_TEMPLATES[key]
        assert template["metadata"][KEY] == lib.selected_twins_manifest(
            template["layers"]
        ), key
        assert "{{layer." in template["metadata"][KEY][0]["twin"], key
    for subtree in AMENITY:
        document = _bound(subtree)
        assert document["metadata"][KEY] == [
            _entry(f"wd-{subtree}-selected-icon", document)
        ], subtree
        # … the raw layer's filter without its gate: the count filter
        assert document["metadata"][KEY][0]["filter"] == ["==", ["get", "count"], 1]
    # the subset templates carry no twin and no manifest
    for key in ((lib.POI_OVERLAY_TEMPLATE, "subset"),):
        assert KEY not in lib.STYLE_TEMPLATES[key]["metadata"], key
        assert lib.selected_twins_manifest(lib.STYLE_TEMPLATES[key]["layers"]) == []


def test_each_document_lists_its_own_twins() -> None:
    documents = _seed_documents()
    expected = {
        "huts": ["wd-huts-selected-icon"],
        "accommodations": ["wd-accommodations-selected-icon"],
        "transport-stops": [
            "transport-stops-selected-icon",
            "transport-stops-selected-detail-icon",
        ],
        "transport-stops-presence": [
            "wd-basemap-transit-stations-other-selected-icon",
            "wd-basemap-transit-stations-selected-icon",
            "wd-basemap-transit-stations-halts-selected-icon",
            "wd-basemap-transit-stops-selected-icon",
        ],
        "accommodations-presence": ["wd-basemap-accommodations-selected-icon"],
        **{subtree: [f"wd-{subtree}-selected-icon"] for subtree in AMENITY},
        **{
            f"{family}-presence": [
                f"wd-basemap-{family}-selected-icon",
                f"wd-basemap-{family}-minor-selected-icon",
            ]
            for family in PRESENCE_FAMILIES
        },
    }
    assert set(documents) == set(expected)
    for name, document in documents.items():
        assert document["metadata"][KEY] == [
            _entry(t, document) for t in expected[name]
        ], name


def test_huts_twin_is_the_hut_icon_redrawn() -> None:
    style = lib.HUTS_STYLE
    by_id = {layer["id"]: layer for layer in style["layers"]}
    twin, icon, plate = (
        by_id["wd-huts-selected-icon"],
        by_id["wd-huts"],
        by_id["wd-huts-selected"],
    )
    # the SAME ladder, parameter token included — a redraw of that icon
    assert twin["layout"]["icon-image"] == icon["layout"]["icon-image"]
    assert twin["layout"]["icon-size"] == icon["layout"]["icon-size"]
    assert "{{huts.icon_scale}}" in json.dumps(twin["layout"]["icon-size"])
    assert twin["paint"]["icon-color"] == icon["paint"]["icon-color"]
    assert twin["paint"]["icon-halo-width"] == icon["paint"]["icon-halo-width"]
    assert twin["paint"]["icon-halo-color"] == "#ffffff"
    assert twin["paint"]["icon-halo-blur"] == 0
    assert twin["filter"] == ["==", ["get", "slug"], ""]
    assert twin["layout"]["icon-allow-overlap"] is True
    assert twin["layout"]["icon-ignore-placement"] is True
    assert "text-field" not in twin["layout"]
    # the plate carries no zoom key (the source floor z5 is its band) and
    # neither does the twin — like the accommodations twin
    assert "minzoom" not in plate and "minzoom" not in twin
    assert style["sources"]["wd-huts"]["promoteId"] == "slug"
    # plate, twin, icon — and the slot list names all three
    ids = [layer["id"] for layer in style["layers"]]
    assert ids[-3:] == ["wd-huts-selected", "wd-huts-selected-icon", "wd-huts"]
    assert style["metadata"]["wd:slot_layers"] == ids


def test_transport_twins_one_per_zoom_band() -> None:
    style = lib.TRANSPORT_STYLE
    by_id = {layer["id"]: layer for layer in style["layers"]}
    for twin_id, icon_id, zoom_range in (
        ("transport-stops-selected-icon", "transport-stops-icons", (14, 17)),
        (
            "transport-stops-selected-detail-icon",
            "transport-stops-icons-detail",
            (17, 24),
        ),
    ):
        twin, icon = by_id[twin_id], by_id[icon_id]
        assert twin["source"] == icon["source"] == "transitland_stops"
        assert twin["source-layer"] == icon["source-layer"] == "stops"
        # the BAND's zoom range: exactly one transport twin draws at any
        # zoom (the neighborhood band ends where the detail band starts)
        assert (twin["minzoom"], twin.get("maxzoom", 24)) == zoom_range
        assert (icon["minzoom"], icon.get("maxzoom", 24)) == zoom_range
        assert twin["layout"]["icon-image"] == icon["layout"]["icon-image"]
        assert twin["layout"]["icon-size"] == icon["layout"]["icon-size"]
        assert twin["layout"]["icon-allow-overlap"] is True
        assert twin["layout"]["icon-ignore-placement"] is True
        # on the Transitland key — the tiles carry no slug
        assert twin["filter"] == ["==", ["get", "onestop_id"], ""]
        # the band's mode tint, the fixed white halo — the band's own
        # halo is white too (hover is a plate, not a recoloured halo)
        assert twin["paint"]["icon-color"] == icon["paint"]["icon-color"]
        assert twin["paint"]["icon-color"][0] == "case"
        assert twin["paint"]["icon-halo-color"] == "#ffffff"
        assert icon["paint"]["icon-halo-color"] == "#ffffff"
        assert twin["paint"]["icon-halo-width"] == icon["paint"]["icon-halo-width"]
        assert twin["paint"]["icon-halo-blur"] == 0
        assert "text-field" not in twin["layout"]
    # the detail twin rides the detail ladder, the band twin the band's
    for twin_id, icon_id in (
        ("transport-stops-selected-icon", "transport-stops-icons"),
        ("transport-stops-selected-detail-icon", "transport-stops-icons-detail"),
    ):
        assert (
            by_id[twin_id]["layout"]["icon-size"]
            == by_id[icon_id]["layout"]["icon-size"]
        ), twin_id
    # the source promotes the key the twins filter on
    assert style["sources"]["transitland_stops"]["promoteId"] == "onestop_id"
    # hover plate, plate, twin, band — twice
    ids = [layer["id"] for layer in style["layers"]]
    assert ids[3:7] == [
        "transport-stops-hover",
        "transport-stops-selected",
        "transport-stops-selected-icon",
        "transport-stops-icons",
    ]
    assert ids[7:11] == [
        "transport-stops-hover-detail",
        "transport-stops-selected-detail",
        "transport-stops-selected-detail-icon",
        "transport-stops-icons-detail",
    ]
    # the full document carries no slot list — the manifest is its only
    # seed metadata
    assert set(style["metadata"]) == {KEY}


def test_presence_twins_mirror_each_familys_icons() -> None:
    blocks = {
        "accommodations-presence": lib.accommodations_presence_style(),
        "transport-stops-presence": lib.transport_presence_style(),
        **{
            f"{family}-presence": _bound_presence(family)
            for family in PRESENCE_FAMILIES
        },
    }
    assert sorted(blocks) == sorted(
        [
            "accommodations-presence",
            "transport-stops-presence",
            *(f"{family}-presence" for family in PRESENCE_FAMILIES),
        ]
    )
    for slug, block in blocks.items():
        layers = block["layers"]
        # (hover plate, plate, twin, icons) per band: the POI families carry
        # a primary and a minor band, the transport presence its stations
        # and stops
        assert len(layers) % 4 == 0, slug
        twin_ids = []
        for start in range(0, len(layers), 4):
            hover, plate, twin, icons = layers[start : start + 4]
            assert hover["id"] == plate["id"].removesuffix("-selected") + "-hover"
            assert hover["paint"]["circle-radius"] == plate["paint"]["circle-radius"]
            twin_ids.append(twin["id"])
            assert twin["id"] == plate["id"] + SUFFIX, slug
            assert twin["id"] == EXPECTED_TWINS[twin["id"]][0] + SUFFIX, slug
            assert icons["id"] == EXPECTED_TWINS[twin["id"]][1], slug
            assert (
                twin["source"] == icons["source"]
                and twin["source-layer"] == icons["source-layer"]
            )
            # plates and twins carry NO floor: a place picked below its
            # band's floor or importance gate still shows ring + icon
            assert "minzoom" not in twin and "minzoom" not in plate, slug
            assert "maxzoom" not in twin, slug
            assert twin["layout"]["icon-image"] == icons["layout"]["icon-image"], slug
            assert twin["layout"]["icon-size"] == icons["layout"]["icon-size"], slug
            assert twin["layout"]["icon-allow-overlap"] is True, slug
            assert twin["layout"]["icon-ignore-placement"] is True, slug
            assert twin["paint"]["icon-color"] == icons["paint"]["icon-color"], slug
            assert twin["paint"]["icon-halo-color"] == "#ffffff", slug
            assert (
                twin["paint"]["icon-halo-width"] == icons["paint"]["icon-halo-width"]
            ), slug
            assert twin["paint"]["icon-halo-blur"] == 0, slug
            assert "text-field" not in twin["layout"], slug
            expected_id = "onestop_id" if slug == "transport-stops-presence" else "slug"
            promoted = block["sources"][twin["source"]]["promoteId"]
            assert promoted == expected_id, slug
            assert twin["filter"] == ["==", ["get", expected_id], ""], slug
        # a presence block carries the manifest and nothing else in its
        # metadata — placement is the keeper band (no slot)
        assert block["metadata"] == {KEY: [_entry(t, block) for t in twin_ids]}, slug
        assert "slot" not in block, slug
    # the twin's icon is never a label layer (the names ride the icons)
    (
        *_other,
        _hover,
        transport_plate,
        transport_twin,
        transport_icons,
        _h0,
        _h1,
        _h2,
        _h3,
        _s0,
        _s1,
        _s2,
        _s3,
    ) = blocks["transport-stops-presence"]["layers"]
    assert transport_icons["id"] == "wd-basemap-transit-stations"
    # no floor on the twin: a picked station shows below it
    assert "minzoom" not in transport_twin
    # the stations ride their own class ladders (rail/metro bigger)
    assert (
        transport_twin["layout"]["icon-size"] == transport_icons["layout"]["icon-size"]
    )


def test_accommodations_and_amenity_twins_keep_their_size_rule() -> None:
    """#617: the accommodations twin is EXPRESSION-identical to its icon
    (the owner-tuned individual ladder, the icon_scale token on every
    stop); the amenity template's twin carries the cluster ladder, whose
    count scale is the identity at count 1 — the raw layer's size."""
    by_id = {layer["id"]: layer for layer in lib.ACCOMMODATIONS_STYLE["layers"]}
    twin, icon = by_id["wd-accommodations-selected-icon"], by_id["wd-accommodations"]
    assert twin["layout"]["icon-size"] == icon["layout"]["icon-size"]
    assert twin["filter"] == ["==", ["get", "slug"], ""]
    assert twin["layout"]["icon-allow-overlap"] is True
    assert twin["layout"]["icon-ignore-placement"] is True
    for subtree in AMENITY:
        by_id = {layer["id"]: layer for layer in _bound(subtree)["layers"]}
        twin = by_id[f"wd-{subtree}-selected-icon"]
        icon = by_id[f"wd-{subtree}"]
        assert twin["filter"] == ["==", ["get", "slug"], ""], subtree
        assert twin["layout"]["icon-allow-overlap"] is True, subtree
        assert twin["layout"]["icon-ignore-placement"] is True, subtree
        _assert_same_size(
            twin["layout"]["icon-size"], icon["layout"]["icon-size"], subtree
        )
        # ... and the two are NOT the same expression (the count scale)
        assert twin["layout"]["icon-size"] != icon["layout"]["icon-size"], subtree
        assert twin["layout"]["icon-size"][4][2:] == [1, lib._CLUSTER_COUNT_SCALE]


def test_slot_layers_list_each_twin_right_after_its_plate() -> None:
    """``wd:slot_layers`` stays in sync where it enumerates the overlay's
    layers (huts, accommodations, the amenity template)."""
    documents = {
        "huts": lib.HUTS_STYLE,
        "accommodations": lib.ACCOMMODATIONS_STYLE,
        "restaurant": _bound("restaurant"),
    }
    for name, document in documents.items():
        ids = [layer["id"] for layer in document["layers"]]
        slots = document["metadata"]["wd:slot_layers"]
        assert set(slots) == set(ids), name
        for entry in document["metadata"][KEY]:
            assert slots.index(entry["twin"]) == slots.index(entry["plate"]) + 1, name
    # the template's slot list binds with the manifest ids
    template = lib.STYLE_TEMPLATES[(lib.POI_OVERLAY_TEMPLATE, "full")]["metadata"]
    assert template[KEY] == [
        {
            "plate": "wd-{{layer.slug}}-selected",
            "twin": "wd-{{layer.slug}}-selected-icon",
            "icons": "wd-{{layer.slug}}",
            "id": "slug",
            # the published twin filter is a binding in a template (the
            # icon layer's own filter still is one)
            "filter": "{{layer.raw_plate_filter}}",
        }
    ]
    assert template["wd:slot_layers"][2:4] == [
        "wd-{{layer.slug}}-selected",
        "wd-{{layer.slug}}-selected-icon",
    ]
    assert template["wd:slot_layers"][0] == "wd-{{layer.slug}}-hover"


# ── the subset profile, the manifest derivation, the composition ──────


def test_subset_documents_carry_no_twin_and_no_manifest() -> None:
    """The Leaflet subset has no feature-state, so no plates and no twins
    — the huts twin added to the full document must not leak into the
    huts subset twin (derived from the full one by explicit surgery)."""
    documents = {
        "huts": lib.HUTS_STYLE_SUBSET,
        "accommodations": lib.ACCOMMODATIONS_STYLE_SUBSET,
        "transport-stops": lib.TRANSPORT_STYLE_SUBSET,
        **{subtree: _bound(subtree, "subset") for subtree in AMENITY},
    }
    for name, document in documents.items():
        ids = [layer["id"] for layer in document["layers"]]
        assert not [layer_id for layer_id in ids if "selected" in layer_id], name
        assert not _twins_of(document), name
        assert KEY not in document.get("metadata", {}), name
        assert lib.selected_twins_manifest(document["layers"]) == [], name


def test_the_manifest_is_derived_from_the_twin_layers() -> None:
    """One source of truth: a twin documents the icon layer it mirrors
    in a ``//`` editor comment, and the manifest reads it off the
    finished layer list — it can never drift from the layers. The
    comment itself never reaches a client."""
    plate = {"id": "x-selected", "type": "circle", "source": "s", "minzoom": 3}
    icon = {
        "id": "x",
        "type": "symbol",
        "source": "s",
        "source-layer": "l",
        "layout": {"icon-image": "i", "icon-size": 1},
        "paint": {"icon-color": "c", "icon-halo-width": 1},
    }
    twin = lib._selected_icon_twin(
        plate=plate, icon_layer=icon, id_property="onestop_id"
    )
    # the annotation records the icon layer, the id property — and the
    # ungated filter a prepared twin admits (everything, for an icon
    # layer without a filter)
    assert twin[lib.TWIN_ANNOTATION_KEY] == {
        "icons": "x",
        "id": "onestop_id",
        "filter": True,
    }
    assert lib.TWIN_ANNOTATION_KEY.startswith("//")
    assert lib.selected_twins_manifest([plate, twin, icon]) == [
        {
            "plate": "x-selected",
            "twin": "x-selected-icon",
            "icons": "x",
            "id": "onestop_id",
            "filter": True,
        }
    ]
    # an icon layer with a gate publishes the same filter without it
    gated = {
        **icon,
        "filter": [
            "all",
            ["==", ["get", "count"], 1],
            [">=", ["get", "importance"], ["step", ["zoom"], 60, 15, 0, 17]],
        ],
    }
    twin = lib._selected_icon_twin(plate=plate, icon_layer=gated)
    assert twin[lib.TWIN_ANNOTATION_KEY]["filter"] == ["==", ["get", "count"], 1]
    assert lib.selected_twins_manifest([plate, twin, icon]) == [
        {
            "plate": "x-selected",
            "twin": "x-selected-icon",
            "icons": "x",
            "id": "slug",
            "filter": ["==", ["get", "count"], 1],
        }
    ]
    assert strip_style_comments(twin) == {
        key: value for key, value in twin.items() if not key.startswith("//")
    }
    assert lib._selected_twins_metadata([plate, icon]) == {}
    # the twin takes the plate's zoom range and nothing else of it
    assert twin["minzoom"] == 3 and "maxzoom" not in twin
    # ... and the icon layer's paint and layout are copied, never aliased
    assert twin["layout"]["icon-image"] == "i" and twin["paint"]["icon-color"] == "c"


def test_matches_nothing_reads_the_id_property() -> None:
    assert lib.matches_nothing(lib.SLUG_ID_PROPERTY) == ["==", ["get", "slug"], ""]
    assert lib.matches_nothing(lib.ONESTOP_ID_PROPERTY) == [
        "==",
        ["get", "onestop_id"],
        "",
    ]
    assert (lib.SLUG_ID_PROPERTY, lib.ONESTOP_ID_PROPERTY) == ("slug", "onestop_id")


def test_compose_merges_the_manifests_in_block_order() -> None:
    """A composed basemap lists each presence block's twins in
    composition order (lowest priority first) after its own; a block without the key contributes
    nothing, and a basemap that ends up without twins has no key."""
    blocks = dict(_presence_blocks(LAYERS))  # serve order: highest priority first
    assert list(blocks) == [
        "transport-stops-presence",
        "health_and_emergency-presence",
        "accommodations-presence",
        "outdoor_services-presence",
        "restaurant-presence",
        *(f"{family}-presence" for family in lib.POI_LOW_TIER_FAMILIES),
    ]
    # composed LOWEST priority first (the composer reverses the caller's
    # order): the manifest follows the composition — in DOCUMENT order,
    # so the plain halts' twin (its band sits above the village labels,
    # under the keepers) follows the high tiers' twins, the stops' last
    composed_twins = [
        entry["twin"]
        for slug in reversed(list(blocks))
        for entry in blocks[slug]["metadata"][KEY]
    ]
    halts_twin = "wd-basemap-transit-stations-halts-selected-icon"
    composed_twins.remove(halts_twin)
    composed_twins.insert(
        composed_twins.index("wd-basemap-transit-stops-selected-icon") + 1,
        halts_twin,
    )
    # the lowest-priority block (automotive, its main band first) leads
    assert composed_twins[0] == "wd-basemap-automotive-selected-icon"
    assert composed_twins[1] == "wd-basemap-automotive-minor-selected-icon"
    assert composed_twins[14:16] == [
        "wd-basemap-restaurant-selected-icon",
        "wd-basemap-restaurant-minor-selected-icon",
    ]
    assert composed_twins[-2] == "wd-basemap-transit-stops-selected-icon"
    assert composed_twins[-1] == "wd-basemap-transit-stations-halts-selected-icon"
    # the rail/metro twin rides the TOP tier: the manifest lists it last,
    # where the composed document does
    top_twin = "wd-basemap-transit-stations-selected-icon"
    composed_twins.remove(top_twin)
    composed_twins.append(top_twin)
    for basemap in ("wd-outdoor-base-mtk-hill", "wd-outdoor-base-ofm-hill"):
        bare = _fixture_style(basemap)
        doc = lib.compose_basemap_style(
            deepcopy(bare), [deepcopy(b) for b in blocks.values()], anchors=None
        )
        assert doc["metadata"][KEY] == [_entry(t, doc) for t in composed_twins], basemap
        # the basemap's own metadata survives untouched
        own = {k: v for k, v in doc["metadata"].items() if k != KEY}
        assert own == bare.get("metadata", {})
        _check_contract(basemap, strip_style_comments(doc))

    # a basemap with twins of its own keeps them first, its other
    # metadata intact; a block that carries twins appends theirs
    own_doc: dict[str, Any] = {
        "version": 8,
        "layers": [{"id": "bg", "type": "background"}],
        "metadata": {
            KEY: [_entry("wd-huts-selected-icon", lib.HUTS_STYLE)],
            "maptoolkit:legend": {"version": 1},
        },
    }
    out = lib.compose_basemap_style(
        deepcopy(own_doc),
        [blocks["restaurant-presence"], {"layers": [{"id": "later"}]}],
    )
    assert out["metadata"] == {
        KEY: [
            _entry("wd-huts-selected-icon", lib.HUTS_STYLE),
            _entry(
                "wd-basemap-restaurant-selected-icon", blocks["restaurant-presence"]
            ),
            _entry(
                "wd-basemap-restaurant-minor-selected-icon",
                blocks["restaurant-presence"],
            ),
        ],
        "maptoolkit:legend": {"version": 1},
    }
    # the appended entries are copies — the block's list is not aliased
    assert (
        out["metadata"][KEY][1] is not blocks["restaurant-presence"]["metadata"][KEY][0]
    )
    # nothing brings a twin: no key appears, nothing else changes
    plain = {"version": 8, "layers": [{"id": "bg", "type": "background"}]}
    out = lib.compose_basemap_style(plain, [{"layers": [{"id": "later"}]}])
    assert "metadata" not in out
    assert lib.compose_basemap_style({"version": 8, "layers": []}, []) == {
        "version": 8,
        "layers": [],
    }
    # a malformed manifest on a block reads as none (or drops the bad entry)
    odd: dict[str, Any] = {"layers": [{"id": "later"}], "metadata": {KEY: "nope"}}
    out = lib.compose_basemap_style(deepcopy(plain), [odd])
    assert "metadata" not in out
    odd = {
        "layers": [{"id": "later"}],
        "metadata": {KEY: [_entry("wd-huts-selected-icon", lib.HUTS_STYLE), 5]},
    }
    out = lib.compose_basemap_style(deepcopy(plain), [odd])
    assert out["metadata"] == {KEY: [_entry("wd-huts-selected-icon", lib.HUTS_STYLE)]}


def test_composed_basemap_twins_sit_with_their_blocks() -> None:
    """In the composed document each twin sits right after its plate; the
    presence's HIGH tier — plates and twins included — lands as one
    contiguous run directly below the keeper band, its LOW tier (the
    icon+name layers of the street-label placement) as one run below the
    street labels, and nothing outside those runs moves."""
    from tests.apps.basemaps.test_style_profiles import (
        PRESENCE_HALTS_STACK,
        PRESENCE_LOW_STACK,
        PRESENCE_STACK,
        PRESENCE_TOP_STACK,
    )

    blocks = dict(_presence_blocks(LAYERS))
    bare = _fixture_style("wd-outdoor-base-mtk-hill")
    composed = lib.compose_basemap_style(
        deepcopy(bare), [deepcopy(b) for b in blocks.values()], anchors=None
    )
    bare_ids = [layer["id"] for layer in bare["layers"]]
    ids = [layer["id"] for layer in composed["layers"]]
    stack = [layer_id for layer_id in ids if layer_id.startswith("wd-basemap-")]
    assert len(stack) == (
        len(PRESENCE_STACK)
        + len(PRESENCE_LOW_STACK)
        + len(PRESENCE_HALTS_STACK)
        + len(PRESENCE_TOP_STACK)
    )
    # every twin right after its plate
    for layer_id in stack:
        if layer_id.endswith("-selected-icon"):
            plate = layer_id.removesuffix("-icon")
            assert ids.index(layer_id) == ids.index(plate) + 1, layer_id
    # nothing but the presence moved
    assert [i for i in ids if not i.startswith("wd-basemap-")] == bare_ids
    # the high tier: one contiguous run, directly below the village
    # labels (the presence cap — owner 2026-12-27: the overlays' band,
    # the first keeper, starts right above them)
    keeper = lib.presence_cap_index(composed["layers"])
    assert keeper is not None
    assert ids[keeper - len(PRESENCE_STACK) : keeper] == PRESENCE_STACK
    # the rank-≥15 labels, then the plain halts' run (just below the
    # overlays' slot), then the first keeper — nothing else in between
    after = keeper
    assert ids[after : after + 2] == [
        "place_point_label_rank_3_ge15",
        "place_line_label_rank_3",
    ]
    assert ids[after + 2 : after + 2 + len(PRESENCE_HALTS_STACK)] == (
        PRESENCE_HALTS_STACK
    )
    assert ids[after + 2 + len(PRESENCE_HALTS_STACK)] == "place_peak_label_rank_3"
    # the low tier: one contiguous run below the street labels
    low = ids.index(PRESENCE_LOW_STACK[0])
    assert ids[low : low + len(PRESENCE_LOW_STACK)] == PRESENCE_LOW_STACK
    assert low + len(PRESENCE_LOW_STACK) <= ids.index("road_path_label")
    # the top tier: the end of the style, before every other symbol layer
    assert ids[-len(PRESENCE_TOP_STACK) :] == PRESENCE_TOP_STACK


# ── served (database) ──────────────────────────────────────────────────


@pytest.mark.django_db
def test_served_documents_carry_the_twins_and_the_manifest() -> None:
    """Serve-time parity: the style endpoint serves the twins and the
    manifest next to its own serving metadata (``wd:slug`` / …), for an
    inline overlay, the template-bound overlays and the composed
    basemaps."""
    call_command("map_seed", verbosity=0)
    client = Client()
    for slug, twins in (
        ("huts", ["wd-huts-selected-icon"]),
        (
            "transport-stops",
            [
                "transport-stops-selected-icon",
                "transport-stops-selected-detail-icon",
            ],
        ),
        ("accommodations", ["wd-accommodations-selected-icon"]),
        ("restaurant", ["wd-restaurant-selected-icon"]),
    ):
        response = client.get(f"/v1/map/styles/{slug}.json?profile=full")
        assert response.status_code == 200, slug
        document = response.json()
        assert document["metadata"][KEY] == [_entry(t, document) for t in twins], slug
        assert document["metadata"]["wd:slug"] == slug  # serving metadata coexists
        assert "wd:version" in document["metadata"], slug
        assert not any(
            key.startswith("//") for layer in document["layers"] for key in layer
        )
        _check_contract(slug, document)
    for basemap in (
        "wd-outdoor-base-mtk-hill",
        "wd-outdoor-base-mtk",
        "wd-outdoor-base-ofm-hill",
    ):
        response = client.get(f"/v1/map/styles/{basemap}.json")
        assert response.status_code == 200, basemap
        document = response.json()
        # composition order: the lowest priority first, every band's twin —
        # the seven low-tier families (catalog order reversed, both bands)
        # before tier A
        assert [entry["twin"] for entry in document["metadata"][KEY]] == [
            *(
                f"wd-basemap-{family}-{band}selected-icon"
                for family in reversed(lib.POI_LOW_TIER_FAMILIES)
                for band in ("", "minor-")
            ),
            "wd-basemap-restaurant-selected-icon",
            "wd-basemap-restaurant-minor-selected-icon",
            "wd-basemap-outdoor_services-selected-icon",
            "wd-basemap-outdoor_services-minor-selected-icon",
            "wd-basemap-accommodations-selected-icon",
            "wd-basemap-health_and_emergency-selected-icon",
            "wd-basemap-health_and_emergency-minor-selected-icon",
            "wd-basemap-transit-stations-other-selected-icon",
            "wd-basemap-transit-stops-selected-icon",
            # the plain halts sit just below the overlays' slot: after
            # every high-tier twin, before the top
            "wd-basemap-transit-stations-halts-selected-icon",
            # the route-rich rail/metro stations ride the top tier: last
            # in the document, so last in the manifest
            "wd-basemap-transit-stations-selected-icon",
        ], basemap
        # the serving metadata rides next to the composed manifest
        assert document["metadata"]["wd:slug"] == basemap
        assert "wd:version" in document["metadata"]
        _check_contract(basemap, document)
    # the subset profile serves no twins — and no manifest
    response = client.get("/v1/map/styles/huts.json?profile=subset")
    assert response.status_code == 200
    assert KEY not in response.json().get("metadata", {})
    assert not _twins_of(response.json())


def test_fixture_styles_carry_no_twins() -> None:
    """The committed authored basemap fixtures under ``fixtures/styles/``
    (no seed metadata) are not part of the manifest contract — only the
    seed's documents are."""
    fixtures = Path(lib.__file__).resolve().parent / "fixtures" / "styles"
    gated = json.loads(
        (fixtures / "poi-overlay-gated-sample--medium--full.json").read_text()
    )
    assert gated["metadata"][KEY] == [
        _entry("wd-health_and_emergency-selected-icon", gated)
    ]
    _check_contract("gated-sample", gated)
    for path in fixtures.glob("wd-outdoor-base-*.json"):
        assert not _twins_of(json.loads(path.read_text())), path.name
