"""map_seed + style templates: parity, ownership, conversion, presence, dump.

Openspec ``map-style-templates`` (PR B — the POI overlays bind the
``poi-overlay`` template pair; PR C — the POI presence), the parts the
seed owns:

* PARITY (requirement "Parity on conversion"): the twenty pre-conversion
  documents are committed under ``fixtures/style_parity/`` with a
  ``MANIFEST.sha256``; the template bound with each group's seeded
  bindings equals them — subset exactly, full modulo the
  ``{{poi.icon_scale}}`` multiplier — compared as canonical JSON text.
* The importance-gate hooks (requirement "Optional importance gate"):
  off in the seed, the documented filter example pinned as a committed
  gated sample both CI validators check, ``tile_extra_params`` restricted
  to the cluster parameters the frontend forwards.
* SEED OWNERSHIP (requirement "Seed ownership by content fingerprint"):
  the whole matrix of design D7 on a real seeded database — untouched
  content follows the seed, hand edits survive, detached rows stay
  detached, ``--force-styles`` reclaims, the digest-less first run
  claims and reports reference differences, the no-op run writes
  nothing, a customized template keeps its bound rows consistent, and
  the gate aborts before any style write.
* The converting run on a database seeded with inline styles.
* The POI presence (requirement "Shared POI presence template"): rows,
  composition order, namespace, tile-URL parity with the overlay,
  subset basemaps uncomposed.
* ``dump_map_styles`` without a database: bound documents, bound
  presence blocks, file names unchanged, the gated sample untouched.
* The reserved-prefix system check.

Database tests are grouped: every ``map_seed`` run costs ~30 s (the
non-style syncs — legends, category links — dominate), so one test
walks several scenarios on the same seeded catalog.
"""

from __future__ import annotations

import hashlib
import io
import json
import re
import shutil
from collections.abc import Callable
from contextlib import AbstractContextManager
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import parse_qsl

import pgtrigger
import pytest

from django.conf import settings
from django.core.cache import cache
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from django.db.models import Model
from django.test import Client
from django.test.utils import CaptureQueriesContext

import server.apps.basemaps.apps as basemaps_apps
from server.apps.basemaps import binding, validation
from server.apps.basemaps import seed_lib as lib
from server.apps.basemaps.management.commands import map_seed
from server.apps.basemaps.management.commands.dump_map_styles import (
    Command as DumpCommand,
)
from server.apps.basemaps.management.commands.dump_map_styles import _presence_blocks
from server.apps.basemaps.management.commands.map_seed import (
    PARAMETERS,
    STYLE_SPEC_VERSION,
    STYLE_TEMPLATES,
)
from server.apps.basemaps.models import (
    MapLayer,
    MapLayerParameter,
    MapParameter,
    MapStyleTemplate,
)
from server.apps.basemaps.resolution import resolve_tokens, strip_style_comments
from server.apps.basemaps.validation import SUBSET_REVISION

FIXTURES = Path(lib.__file__).resolve().parent / "fixtures"
PARITY = FIXTURES / "style_parity"
GROUPS = tuple(lib.AMENITY_OVERLAYS)
FULL, SUBSET = "full", "subset"
#: The documented importance gate (design D6 A, spec "Optional importance
#: gate").
GATE: list[Any] = [
    "all",
    ["==", ["get", "count"], 1],
    [">=", ["get", "importance"], ["step", ["zoom"], 65, 11, 50, 13, 30, 14, 0]],
]
POI_PRESENCE_SLUGS = sorted(
    f"{family}-presence" for family in lib.POI_PRESENCE_FAMILIES
)
WODORE_BASEMAPS = (
    "wd-outdoor-base-mtk-hill",
    "wd-outdoor-base-mtk",
    "wd-outdoor-base-ofm-hill",
)


# ── helpers ────────────────────────────────────────────────────────────


def _fixture(group: str, profile: str) -> dict[str, Any]:
    return json.loads((PARITY / f"{group}--medium--{profile}.json").read_text())


def _values(group: str, profile: str = FULL, **overrides: Any) -> dict[str, Any]:
    """The effective binding values of a seeded POI row."""
    spec = lib.AMENITY_OVERLAYS[group]
    key = (lib.POI_OVERLAY_TEMPLATE, profile)
    return binding.effective_values(
        lib.STYLE_TEMPLATE_SCHEMAS[key],
        {**lib.poi_bindings(group, profile), **overrides},
        binding.builtin_binding_values(group, float(spec.min_zoom), None),
    )


def _bound(
    group: str, profile: str = FULL, *, resolved: bool = True, **overrides: Any
) -> dict[str, Any]:
    """``poi-overlay`` bound for one seeded group (parameters resolved to
    the seed default unless ``resolved=False``)."""
    document = binding.bind_style(
        lib.STYLE_TEMPLATES[(lib.POI_OVERLAY_TEMPLATE, profile)],
        _values(group, profile, **overrides),
    )
    if not resolved:
        return document
    return resolve_tokens(strip_style_comments(document), {lib.POI_ICON_SCALE_PARAM: 1})


def _expected_full(group: str) -> dict[str, Any]:
    """The full fixture in its post-conversion shape: every scalar stop
    ``v`` of the raw layer's ``icon-size`` as ``["*", v, 1]``, every
    count-scaled stop of ``-clusters``/``-selected-icon`` as
    ``["*", v, 1, COUNT_SCALE]`` — nothing else."""
    expected = _fixture(group, FULL)
    by_id = {layer["id"]: layer for layer in expected["layers"]}
    source = f"wd-{group}"
    for layer_id in (f"{source}-clusters", f"{source}-selected-icon"):
        size = by_id[layer_id]["layout"]["icon-size"]
        stops = list(zip(size[3::2], size[4::2], strict=True))
        assert all(
            value[:2] == ["*", value[1]] and len(value) == 3 for _z, value in stops
        )
        by_id[layer_id]["layout"]["icon-size"] = [
            "interpolate",
            ["linear"],
            ["zoom"],
            *[
                item
                for zoom, value in stops
                for item in (zoom, ["*", value[1], 1, value[2]])
            ],
        ]
    size = by_id[source]["layout"]["icon-size"]
    stops = list(zip(size[3::2], size[4::2], strict=True))
    assert all(isinstance(value, (int, float)) for _z, value in stops)
    by_id[source]["layout"]["icon-size"] = [
        "interpolate",
        ["linear"],
        ["zoom"],
        *[item for zoom, value in stops for item in (zoom, ["*", value, 1])],
    ]
    return expected


def _seed(**options: Any) -> str:
    """Run ``map_seed``; return its stdout."""
    out = io.StringIO()
    call_command("map_seed", stdout=out, **options)
    return out.getvalue()


def _editor_form(document: Any) -> Any:
    """A JSON document as the admin editor stores it (review round 3, B1):
    the browser's round-trip (``JSON.parse`` → ``JSON.stringify``) has one
    number type, so every integral float comes back an integer
    (``5.0`` → ``5``) and nothing else changes. Python's ``==`` hides the
    difference (``5 == 5.0``); ``json.dumps`` and the digests show it."""
    if isinstance(document, float):
        return int(document) if document.is_integer() else document
    if isinstance(document, dict):
        return {key: _editor_form(child) for key, child in document.items()}
    if isinstance(document, list):
        return [_editor_form(child) for child in document]
    return document


def _strict_digest(content: Any) -> str:
    """The fingerprint the seed recorded BEFORE review round 3 (B1): the
    strict canonical JSON, which keeps ``5.0`` and ``5`` apart."""
    return hashlib.sha256(binding.canonical_json(content).encode()).hexdigest()[:16]


def _snapshot() -> dict[str, Any]:
    """Style content + timestamps of every row the no-op rule protects."""
    return {
        "layers": list(
            MapLayer.objects.order_by("pk").values_list(
                "pk", "slug", "modified", "style", "style_bindings", "seed_digest"
            )
        ),
        "templates": list(
            MapStyleTemplate.objects.order_by("pk").values_list(
                "pk", "slug", "profile", "modified", "document", "seed_digest"
            )
        ),
    }


def _no_style_writes(queries: list[dict[str, str]]) -> list[str]:
    """INSERT/UPDATE statements on the two style-owning tables."""
    return [
        sql
        for query in queries
        if 'basemaps_maplayer"' in (sql := query["sql"])
        or "basemaps_mapstyletemplate" in sql
        if sql.lstrip().upper().startswith(("INSERT", "UPDATE"))
    ]


def _row(slug: str, profile: str = FULL) -> MapLayer:
    row = MapLayer.objects.select_related("style_template").get(
        slug=slug, spec="medium", profile=profile
    )
    return row


def _served(slug: str, profile: str = FULL, query: str = "") -> dict[str, Any]:
    response = Client().get(f"/v1/map/styles/{slug}.json?profile={profile}{query}")
    assert response.status_code == 200, (slug, response.status_code)
    return response.json()


def _comparable(document: dict[str, Any]) -> dict[str, Any]:
    """A served document back in seed form: the serve-time metadata
    (``wd:slug``/``wd:version``/…), the resolved tile origin and the
    injected asset versions removed. The seed-owned metadata stays —
    ``wd:slot_layers`` and the ``wd:selected_twins`` manifest."""
    text = json.dumps(document).replace(
        f'"{settings.MARTIN_TILE_URL}', '"{{env:MARTIN_TILE_URL}}'
    )
    text = re.sub(r"[?&]v=[0-9a-f]{16}", "", text)
    stripped = json.loads(text)
    stripped["metadata"] = {
        key: value
        for key, value in stripped.get("metadata", {}).items()
        if not key.startswith("wd:")
        or key in ("wd:slot_layers", lib.SELECTED_TWINS_METADATA_KEY)
    }
    return stripped


def _resolved(document: dict[str, Any]) -> dict[str, Any]:
    """A bound document with its parameter tokens at the seed defaults."""
    return resolve_tokens(strip_style_comments(document), {lib.POI_ICON_SCALE_PARAM: 1})


def _tile_url(document: dict[str, Any], source: str) -> str:
    """A source's tile URL as served — the serve-time asset version
    (``&v=…``) stripped."""
    tiles: str = document["sources"][source]["tiles"][0]
    return re.sub(r"&v=[0-9a-f]{16}", "", tiles)


def _param_names(url: str) -> set[str]:
    return {name for name, _value in parse_qsl(url.partition("?")[2])}


def _filters(document: dict[str, Any]) -> list[Any]:
    return [layer.get("filter") for layer in document["layers"]]


# ── Parity on conversion ───────────────────────────────────────────────


class TestParity:
    """Requirement "Parity on conversion", scenario "Bound equals stored"."""

    @pytest.mark.parametrize("group", GROUPS)
    def test_subset_documents_equal_the_fixture_exactly(self, group: str) -> None:
        assert binding.canonical_json(_bound(group, SUBSET)) == binding.canonical_json(
            _fixture(group, SUBSET)
        ), group

    @pytest.mark.parametrize("group", GROUPS)
    def test_full_documents_equal_the_fixture_modulo_the_multiplier(
        self, group: str
    ) -> None:
        bound = _bound(group, FULL)
        assert binding.canonical_json(bound) == binding.canonical_json(
            _expected_full(group)
        ), group
        # and NOT equal without the transformation — the conversion is
        # visible in exactly the three icon ladders
        assert binding.canonical_json(bound) != binding.canonical_json(
            _fixture(group, FULL)
        )

    @pytest.mark.parametrize("group", GROUPS)
    def test_integral_floats_normalize(self, group: str) -> None:
        """``MapLayer.min_zoom`` is a FloatField; the bound ``minzoom`` is
        the integer ``5``, never ``5.0`` (canonical text would differ)."""
        for profile in (FULL, SUBSET):
            document = _bound(group, profile)
            assert (
                document["sources"][f"wd-{group}"]["minzoom"]
                == lib.AMENITY_OVERLAYS[group].min_zoom
            )
            assert isinstance(document["sources"][f"wd-{group}"]["minzoom"], int)
            assert '"minzoom":5.0' not in binding.canonical_json(document)

    def test_the_multiplier_is_the_only_template_difference(self) -> None:
        """Token shape in the template: ``["*", v, "{{poi.icon_scale}}"]`` on
        the raw layer's scalar stops, ``["*", v, "{{poi.icon_scale}}",
        COUNT_SCALE]`` on the count-scaled stops; nothing else carries a
        parameter token, and the subset template carries none."""
        template = lib.STYLE_TEMPLATES[(lib.POI_OVERLAY_TEMPLATE, FULL)]
        assert validation.unknown_tokens(template) == {lib.POI_ICON_SCALE_PARAM}
        assert validation.unknown_binding_tokens(template)  # a template binds
        assert validation.unknown_binding_tokens(_bound("restaurant")) == set()
        tokens = lib.POI_ICON_SCALE_TOKEN
        count_scale = lib._CLUSTER_COUNT_SCALE
        ladders = [
            layer["layout"]["icon-size"]
            for layer in template["layers"]
            if "icon-size" in layer["layout"]
        ]
        assert len(ladders) == 3  # -clusters, -selected-icon, the raw layer
        flat = [stop for ladder in ladders for stop in _stops(ladder)]
        assert len(flat) == 24  # 8 stops × 3 ladders
        for stop in flat:
            assert stop[0] == "*" and stop[2] == tokens, stop
            assert stop[1:] in ([stop[1], tokens], [stop[1], tokens, count_scale])
        subset = lib.STYLE_TEMPLATES[(lib.POI_OVERLAY_TEMPLATE, SUBSET)]
        assert validation.unknown_tokens(subset) == set()
        for layer in subset["layers"]:
            for value in _stops(layer["layout"]["icon-size"]):
                assert isinstance(value, (int, float)), value  # baked

    def test_manifest_lists_every_fixture_with_its_sha256(self) -> None:
        lines = (PARITY / "MANIFEST.sha256").read_text().split("\n")
        entries = {
            line.split("  ", 1)[1]: line.split("  ", 1)[0] for line in lines if line
        }
        assert sorted(entries) == sorted(p.name for p in PARITY.glob("*.json"))
        assert len(entries) == 20
        for name, digest in entries.items():
            assert hashlib.sha256((PARITY / name).read_bytes()).hexdigest() == digest

    def test_every_parity_fixture_passes_the_profile_stack(self) -> None:
        """The committed references are valid documents of their profile —
        a corrupted fixture must fail here, not only in the parity diff."""
        for group in GROUPS:
            validation.validate_style_spec(_fixture(group, FULL))
            validation.validate_subset_style(_fixture(group, SUBSET))


def _stops(ladder: list[Any]) -> list[Any]:
    """Stop values of a zoom ``interpolate`` ladder."""
    assert ladder[:3] == ["interpolate", ["linear"], ["zoom"]]
    return ladder[4::2]


# ── The templates and their schemas ────────────────────────────────────


class TestTemplateContracts:
    def test_schemas_declare_every_token_and_are_well_formed(self) -> None:
        for key, document in lib.STYLE_TEMPLATES.items():
            schema = lib.STYLE_TEMPLATE_SCHEMAS[key]
            assert binding.schema_errors(schema) == [], key
            undeclared = (
                binding.binding_tokens(document)
                - binding.BUILTIN_BINDING_KEYS
                - binding.declared_binding_keys(schema)
            )
            assert not undeclared, (key, undeclared)
            assert not binding.BUILTIN_BINDING_KEYS & set(schema), key

    def test_bound_documents_pass_the_profile_stack(self) -> None:
        """Subset twins walker-clean, full documents full-profile-only —
        the contracts ``test_amenity_overlays`` pinned before the
        conversion, now on bound documents."""
        for group in GROUPS:
            validation.validate_subset_style(_bound(group, SUBSET))
            validation.validate_style_spec(_bound(group, FULL))
            with pytest.raises(validation.StyleValidationError):
                validation.validate_subset_style(_bound(group, FULL))

    def test_bindings_are_data_from_the_band_table(self) -> None:
        assert set(lib.POI_BINDINGS) == set(GROUPS)
        for group, spec in lib.AMENITY_OVERLAYS.items():
            values = lib.poi_bindings(group)
            assert values == {
                "category_tree": group,
                "sprite_collection": group,
                "icon_root": f"wd-sdf-{group}",
                "cluster_max_zoom": spec.cluster_max_zoom,
                "max_label_zoom": spec.max_label_zoom,
                "raw_min_zoom": spec.raw_min_zoom,
                "raw_filter": lib.poi_raw_filter(spec),
                # … and the same without its zoom gate (the count filter:
                # the gate was the raw filter's only zoom clause)
                "raw_plate_filter": lib.ungated_filter(lib.poi_raw_filter(spec)),
                "tile_extra_params": f"&importance_threshold={spec.graduation}",
            }
            assert values["raw_plate_filter"] == ["==", ["get", "count"], 1]
            # the subset twin binds the regular pack id and no raw filter,
            # and keeps the old floor and the never-graduating tile URL
            subset = lib.poi_bindings(group, SUBSET)
            assert subset["icon_root"] == f"wd-{group}"
            assert "raw_filter" not in subset
            # (no plate and no twin there — no derived filter either)
            assert "raw_plate_filter" not in subset
            assert subset["raw_min_zoom"] == spec.subset_raw_min_zoom
            assert subset["tile_extra_params"] == lib.POI_TILE_EXTRA_PARAMS
            # copies — a caller cannot mutate the table
            values["cluster_max_zoom"] = 99
            assert lib.POI_BINDINGS[group]["cluster_max_zoom"] == spec.cluster_max_zoom

    def test_shared_icon_scale_parameter_shape(self) -> None:
        (parameter,) = [p for p in PARAMETERS if p["slug"] == lib.POI_ICON_SCALE_PARAM]
        assert parameter["kind"] == MapParameter.Kind.number
        assert parameter["default"] == 1
        assert parameter["constraints"] == {"min": 0.5, "max": 2, "step": 0.1}
        # copies on every call — the table cannot be mutated through a row
        assert lib.poi_bindings("restaurant") is not lib.poi_bindings("restaurant")

    def test_icon_root_is_the_sprite_entry_id(self) -> None:
        """The sprite entry's id is the icon-name prefix: a rebound
        ``icon_root`` keeps the document consistent."""
        template = lib.STYLE_TEMPLATES[(lib.POI_OVERLAY_TEMPLATE, FULL)]
        assert template["sprite"][0]["id"] == "{{layer.icon_root}}"
        rebound = _bound("restaurant", icon_root="big")
        assert rebound["sprite"][0]["id"] == "big"
        assert "big:mono/amenity.restaurant" in json.dumps(rebound)

    def test_the_zoom_bindings_are_integers(self) -> None:
        """Review round 3, S5: every zoom binding is declared ``integer``
        with a whole-number range — the tile function casts
        ``max_label_zoom`` and ``cluster_max_zoom`` ``::int`` (a ``12.5``
        passed every gate as a ``number`` and failed every tile), and the
        label steps take whole zooms too."""
        zooms = {"cluster_max_zoom", "max_label_zoom", "label_min_zoom"}
        declared = {
            (key, name): entry
            for key, schema in lib.STYLE_TEMPLATE_SCHEMAS.items()
            for name, entry in schema.items()
            if name in zooms
        }
        assert (
            len(declared) == 7
        )  # cluster_max_zoom ×3, max_label_zoom ×3, label_min_zoom
        for (key, name), entry in declared.items():
            assert entry["type"] == "integer", (key, name)
            assert entry["min"] == 0 and isinstance(entry["max"], int), (key, name)
        assert not [
            name
            for schema in lib.STYLE_TEMPLATE_SCHEMAS.values()
            for name, entry in schema.items()
            if entry["type"] == "number"
        ]
        for key, schema in lib.STYLE_TEMPLATE_SCHEMAS.items():
            assert binding.schema_errors(schema) == [], key
        # the seeded values are integers (never floats, never bools)
        for group in GROUPS:
            for profile in (FULL, SUBSET):
                bindings = binding.effective_values(
                    lib.STYLE_TEMPLATE_SCHEMAS[(lib.POI_OVERLAY_TEMPLATE, profile)],
                    lib.poi_bindings(group, profile),
                    {},
                )
                for name in ("cluster_max_zoom", "max_label_zoom"):
                    assert type(bindings[name]) is int, (group, profile, name)
        for family in lib.POI_PRESENCE_FAMILIES:
            bindings = binding.effective_values(
                lib.STYLE_TEMPLATE_SCHEMAS[(lib.POI_PRESENCE_TEMPLATE, FULL)],
                lib.poi_presence_bindings(family),
                {},
            )
            for name in ("label_min_zoom", "cluster_max_zoom", "max_label_zoom"):
                assert type(bindings[name]) is int, (family, name)


# ── Optional importance gate ───────────────────────────────────────────


class TestImportanceGate:
    def test_on_by_default_since_2026_12_24(self) -> None:
        """Owner 2026-12-24 ("only show when zoomed in … hide by
        importance"): every POI overlay's tile URL carries the
        never-graduating threshold (clusters stand in until the raw
        floor), every full raw layer filters count AND the group's zoom ×
        importance gate; the subset twin keeps the static count filter
        (no ``all``/``>=`` in its whitelist). The SCHEMA defaults stay
        off — the count filter and an empty suffix."""
        for group in GROUPS:
            spec = lib.AMENITY_OVERLAYS[group]
            document = _bound(group, FULL)
            url = _tile_url(document, f"wd-{group}")
            threshold = spec.graduation
            assert f"&importance_threshold={threshold}" in url, url
            assert url.endswith(
                f"&cache_ttl_days=1&importance_threshold={threshold}"
            ), url
            assert f"&cluster_max_zoom={spec.cluster_max_zoom}" in url
            raw = next(
                layer for layer in document["layers"] if layer["id"] == f"wd-{group}"
            )
            assert raw["filter"] == [
                "all",
                ["==", ["get", "count"], 1],
                lib.importance_gate(spec.gate),
            ]
            subset = _bound(group, SUBSET)
            subset_raw = next(
                layer for layer in subset["layers"] if layer["id"] == f"wd-{group}"
            )
            assert subset_raw["filter"] == ["==", ["get", "count"], 1]
            assert _param_names(_tile_url(subset, f"wd-{group}")) == _param_names(url)
        schema = lib.STYLE_TEMPLATE_SCHEMAS[(lib.POI_OVERLAY_TEMPLATE, FULL)]
        assert schema["raw_filter"]["default"] == ["==", ["get", "count"], 1]
        assert schema["tile_extra_params"]["default"] == ""
        assert (
            "raw_filter"
            not in lib.STYLE_TEMPLATE_SCHEMAS[(lib.POI_OVERLAY_TEMPLATE, SUBSET)]
        )

    def test_seeded_tile_urls_name_only_forwarded_cluster_params(self) -> None:
        """The cluster parameters of every seeded tile URL are a subset of
        the frontend's forwarded set (a clicked cluster's members are
        fetched with exactly those)."""
        forwarded = {
            "importance_threshold",
            "cluster_max_zoom",
            "cluster_radius_m",
            "cluster_ref_zoom",
        }
        assert lib.FORWARDABLE_CLUSTER_PARAMS == forwarded
        non_cluster = {"category_tree", "fields", "max_label_zoom", "cache_ttl_days"}
        documents = [
            _bound(group, profile) for group in GROUPS for profile in (FULL, SUBSET)
        ]
        documents += [_bound_presence(family) for family in lib.POI_PRESENCE_FAMILIES]
        for document in documents:
            for source in document["sources"].values():
                names = _param_names(source["tiles"][0])
                assert names - non_cluster <= forwarded, names
                assert names & {"cluster_max_zoom"}

    @pytest.mark.parametrize(
        ("value", "problem"),
        [
            ("", None),
            ("&importance_threshold=65", None),
            # cluster_max_zoom rides the URL template already: its own binding
            ("&importance_threshold=65&cluster_max_zoom=9", "own binding"),
            ("&cluster_low_zoom_offset=4", "cluster_low_zoom_offset"),
            ("&min_importance=60", "min_importance"),
            ("importance_threshold=65", "must start with '&'"),
            ("&importance_threshold", "not a &name=value parameter"),
            ("&&importance_threshold=65", "not a &name=value parameter"),
            (None, "must be a string"),
            (65, "must be a string"),
            # review round 3, S5: every value must cast as the tile function
            # reads it — an integer, except the float cluster_radius_m …
            (
                "&importance_threshold=65.5",
                "importance_threshold='65.5' is not an integer",
            ),
            ("&cluster_ref_zoom=8.5", "is not an integer"),
            ("&importance_threshold=65&cluster_ref_zoom=8", None),
            ("&cluster_radius_m=5000.5", None),
            ("&cluster_radius_m=abc", "cluster_radius_m='abc' is not a number"),
            # confirmation review: what the tile function SURVIVES — the
            # ``::int`` casts are PostgreSQL int4 …
            ("&importance_threshold=2147483647", None),
            ("&importance_threshold=-2147483648", None),
            (
                "&importance_threshold=2147483648",
                (
                    "importance_threshold='2147483648' is outside the PostgreSQL "
                    "integer range -2147483648–2147483647"
                ),
            ),
            (
                "&importance_threshold=99999999999",
                (
                    "importance_threshold='99999999999' is outside the PostgreSQL "
                    "integer range"
                ),
            ),
            # … the zooms stay zooms (the grid formula's ``power(2.0, …)``
            # overflows and its int4 exponent goes out of range otherwise) …
            ("&cluster_ref_zoom=24", None),
            (
                "&cluster_ref_zoom=25",
                "cluster_ref_zoom='25' is outside the zoom range 0–24",
            ),
            (
                "&cluster_ref_zoom=2000000000",
                "cluster_ref_zoom='2000000000' is outside the zoom range 0–24",
            ),
            ("&cluster_ref_zoom=-1", "cluster_ref_zoom='-1' is outside the zoom range"),
            # … and the radius is a finite length on Earth (``float()``
            # turns ``1e400`` into infinity; PostgreSQL accepts ``NaN``)
            ("&cluster_radius_m=40000000", None),
            ("&cluster_radius_m=0", None),
            (
                "&cluster_radius_m=40000001",
                "cluster_radius_m='40000001' is outside 0–40,000,000",
            ),
            ("&cluster_radius_m=-5", "cluster_radius_m='-5' is outside 0–40,000,000"),
            (
                "&cluster_radius_m=1e400",
                "cluster_radius_m='1e400' is outside 0–40,000,000",
            ),
            ("&cluster_radius_m=NaN", "cluster_radius_m='NaN' is not a number"),
            (
                "&cluster_radius_m=Infinity",
                "cluster_radius_m='Infinity' is not a number",
            ),
            # … and no parameter twice (review round 3, nit 1)
            (
                "&importance_threshold=60&importance_threshold=70",
                "'importance_threshold' is set more than once",
            ),
        ],
    )
    def test_tile_extra_params_rule(self, value: Any, problem: str | None) -> None:
        found = lib.tile_extra_params_problem(value)
        assert (found is None) == (problem is None)
        if problem is not None:
            assert problem in (found or "")

    @pytest.mark.parametrize(
        ("name", "raw", "problem"),
        [
            # int4: what the tile function's ``::int`` accepts, no more
            ("importance_threshold", "2147483647", None),
            ("importance_threshold", "-2147483648", None),
            (
                "importance_threshold",
                "2147483648",
                (
                    "importance_threshold='2147483648' is outside the PostgreSQL "
                    "integer range -2147483648–2147483647 — the tile function casts "
                    "importance_threshold ::int and fails every tile of the overlay "
                    "on an overflow"
                ),
            ),
            (
                "importance_threshold",
                "-2147483649",
                "is outside the PostgreSQL integer range",
            ),
            # zooms: inside int4, but the grid formula computes
            # ``power(2.0, cluster_ref_zoom - z)`` (an overflow in the
            # billions) and an int4 exponent (out of range at the bottom)
            ("cluster_ref_zoom", "0", None),
            ("cluster_ref_zoom", "24", None),
            (
                "cluster_ref_zoom",
                "2000000000",
                (
                    "cluster_ref_zoom='2000000000' is outside the zoom range 0–24 — "
                    "cluster_ref_zoom is a zoom, and the tile function's grid formula "
                    "overflows on any other value"
                ),
            ),
            ("cluster_ref_zoom", "-2147483648", "is outside the zoom range 0–24"),
            # its own binding's schema range (0–18) — unreachable through the
            # URL suffix (the template carries it), checked here directly
            ("cluster_max_zoom", "18", None),
            (
                "cluster_max_zoom",
                "19",
                "cluster_max_zoom='19' is outside the zoom range 0–18",
            ),
            # the radius: a finite length on Earth, in metres
            ("cluster_radius_m", "5000.5", None),
            ("cluster_radius_m", "40000000", None),
            (
                "cluster_radius_m",
                "40000001",
                (
                    "cluster_radius_m='40000001' is outside 0–40,000,000 — a cluster "
                    "radius is a finite length on Earth, in metres"
                ),
            ),
            ("cluster_radius_m", "-1", "cluster_radius_m='-1' is outside 0–40,000,000"),
            (
                "cluster_radius_m",
                "1e400",
                "cluster_radius_m='1e400' is outside 0–40,000,000",
            ),
            ("cluster_radius_m", "NaN", "cluster_radius_m='NaN' is not a number"),
        ],
    )
    def test_cluster_param_value_ranges(
        self, name: str, raw: str, problem: str | None
    ) -> None:
        """Confirmation review (integer range): every forwarded cluster
        parameter is bounded to what the tile function survives — checked
        per parameter, since the URL rule rejects ``cluster_max_zoom``
        (carried by the template) before it reaches the value."""
        assert lib.INT4_MIN == -(2**31) and lib.INT4_MAX == 2**31 - 1
        assert lib.CLUSTER_RADIUS_M_MAX == 40_000_000
        assert set(lib.ZOOM_CLUSTER_PARAMS) == {"cluster_max_zoom", "cluster_ref_zoom"}
        found = lib._cluster_param_value_problem(name, raw)
        assert (found is None) == (problem is None)
        if problem is not None:
            assert problem in (found or "")

    def test_the_template_params_are_parsed_not_matched_as_a_substring(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Review round 3, nit 1: the "already carried" check reads the
        tile URL template's PARSED query names — the trailing
        ``{{layer.tile_extra_params}}`` token is the value of
        ``cache_ttl_days``, not a parameter, and a forwarded parameter that
        merely CONTAINS the name of a template parameter (``label_zoom`` in
        ``max_label_zoom``) is not "already carried"."""
        assert lib.POI_TILE_URL_TEMPLATE_PARAMS == {
            "category_tree",
            "fields",
            "max_label_zoom",
            "cluster_max_zoom",
            "cache_ttl_days",
        }
        # the token rides the template, but is no parameter name
        assert "tile_extra_params" in lib.POI_TILE_URL_TEMPLATE
        assert "tile_extra_params" not in lib.POI_TILE_URL_TEMPLATE_PARAMS
        monkeypatch.setattr(
            lib,
            "FORWARDABLE_CLUSTER_PARAMS",
            lib.FORWARDABLE_CLUSTER_PARAMS | {"label_zoom"},
        )
        # the substring test used to reject this as carried by the template
        assert lib.tile_extra_params_problem("&label_zoom=3") is None
        assert lib.tile_extra_params_problem("&cluster_max_zoom=12") == (
            "'cluster_max_zoom' is already carried by the tile URL template — set "
            "it through its own binding"
        )

    def test_gated_sample_equals_the_documented_example(self) -> None:
        """The committed gated sample IS the full template bound for
        ``health_and_emergency`` with the documented ``raw_filter``, its
        parameter tokens resolved — so both CI validators check the exact
        shape an admin would bind (scenario "Filter hook keeps the
        validators green")."""
        sample = json.loads(
            (
                FIXTURES / "styles" / "poi-overlay-gated-sample--medium--full.json"
            ).read_text()
        )
        assert lib.POI_IMPORTANCE_GATE_FILTER == GATE
        regenerated = _bound("health_and_emergency", raw_filter=GATE)
        assert binding.canonical_json(sample) == binding.canonical_json(regenerated)
        # parameter-resolved, no token left
        text = json.dumps(sample)
        assert "{{" not in text.replace("{{env:", "")
        assert "{{layer." not in text and "{{poi." not in text

    def test_gated_sample_differs_from_the_plain_document_in_the_filter_only(
        self,
    ) -> None:
        """Only the raw layer's filter — and the hover plate's embedded
        copy of it (its raw branch IS the raw layer's filter) — differ
        from the plain bound document."""
        sample = json.loads(
            (
                FIXTURES / "styles" / "poi-overlay-gated-sample--medium--full.json"
            ).read_text()
        )
        plain = _bound("health_and_emergency")

        def by_id(document: dict[str, Any]) -> dict[str, dict[str, Any]]:
            return {layer["id"]: layer for layer in document["layers"]}

        raw = by_id(plain)["wd-health_and_emergency"]
        assert raw["filter"] == [
            "all",
            ["==", ["get", "count"], 1],
            lib.importance_gate(lib.AMENITY_OVERLAYS["health_and_emergency"].gate),
        ]
        gated_doc = deepcopy(sample)
        gated = by_id(gated_doc)
        gated["wd-health_and_emergency"]["filter"] = raw["filter"]
        gated["wd-health_and_emergency-hover"]["filter"] = by_id(plain)[
            "wd-health_and_emergency-hover"
        ]["filter"]
        assert gated_doc == plain

    def test_the_documented_example_flattens_by_z14(self) -> None:
        """``65 / 50 / 30 / 0`` with 0 from zoom 14 on: nothing is hidden
        once every place is raw."""
        assert GATE[0] == "all"
        step = GATE[2][2]
        assert step[0] == "step" and step[1] == ["zoom"]
        outputs = step[2::2]
        stops = step[3::2]
        assert outputs == [65, 50, 30, 0]
        assert stops == [11, 13, 14]
        assert outputs[-1] == 0 and stops[-1] == 14
        # the count arm: raw places only, as today
        assert GATE[1] == ["==", ["get", "count"], 1]

    def test_schema_descriptions_state_the_gate_facts(self) -> None:
        full = lib.STYLE_TEMPLATE_SCHEMAS[(lib.POI_OVERLAY_TEMPLATE, FULL)]
        subset = lib.STYLE_TEMPLATE_SCHEMAS[(lib.POI_OVERLAY_TEMPLATE, SUBSET)]
        tile = full["tile_extra_params"]["description"]
        assert tile == subset["tile_extra_params"]["description"]
        assert "NO frontend change" in tile
        assert (
            "importance_threshold, cluster_max_zoom, cluster_radius_m, "
            "cluster_ref_zoom" in tile
        )
        assert "importance_threshold=101" in tile  # the seeded never-graduating value
        raw = full["raw_filter"]["description"]
        assert "type filter" in raw and "REPLACED CLIENT-SIDE" in raw
        assert "FLOORED VIEW zoom" in raw and "z14 BY CHOICE" in raw
        assert "per group" in raw and "importance distribution" in raw
        assert "65, 11, 50, 13, 30, 14, 0" in raw
        assert "poi-overlay-gated-sample--medium--full.json" in raw


# ── The POI presence template ──────────────────────────────────────────


def _presence_values(family: str, **overrides: Any) -> dict[str, Any]:
    return binding.effective_values(
        lib.STYLE_TEMPLATE_SCHEMAS[(lib.POI_PRESENCE_TEMPLATE, FULL)],
        {**lib.poi_presence_bindings(family), **overrides},
        binding.builtin_binding_values(
            f"{family}-presence", float(lib.poi_presence_floor(family)), None
        ),
    )


def _bound_presence(family: str, **overrides: Any) -> dict[str, Any]:
    return strip_style_comments(
        binding.bind_style(
            lib.STYLE_TEMPLATES[(lib.POI_PRESENCE_TEMPLATE, FULL)],
            _presence_values(family, **overrides),
        )
    )


class TestPresenceTemplate:
    """Requirement "Shared POI presence template" — the pure contracts."""

    def test_block_contract(self) -> None:
        """The accommodations presence grammar (design D5) since
        2026-12-24: selection plate, icon twin, and an icon+name layer
        that is collision-aware, importance-gated and importance-sorted
        — in TWO bands (primary + minor); floors, gates and placements
        from the bindings."""
        block = _bound_presence("restaurant")
        assert set(block) == {
            "version",
            "name",
            "glyphs",
            "sprite",
            "sources",
            "layers",
            "metadata",
        }
        assert "slot" not in block
        prefix = "wd-basemap-restaurant-"
        assert [layer["id"] for layer in block["layers"]] == [
            f"{prefix}hover",
            f"{prefix}selected",
            f"{prefix}selected-icon",
            f"{prefix}icons",
            f"{prefix}minor-hover",
            f"{prefix}minor-selected",
            f"{prefix}minor-selected-icon",
            f"{prefix}minor-icons",
        ]
        _hover, plate, _twin, icons, _mh, _minor_plate, _minor_twin, minor = block[
            "layers"
        ]
        # the twins manifest rides the template and binds with the ids —
        # each entry publishes the ungated filter its twin admits
        assert block["metadata"] == {
            lib.SELECTED_TWINS_METADATA_KEY: [
                {
                    "plate": f"{prefix}selected",
                    "twin": f"{prefix}selected-icon",
                    "icons": f"{prefix}icons",
                    "id": "slug",
                    "filter": ["==", ["get", "count"], 1],
                },
                {
                    "plate": f"{prefix}minor-selected",
                    "twin": f"{prefix}minor-selected-icon",
                    "icons": f"{prefix}minor-icons",
                    "id": "slug",
                    "filter": ["==", ["get", "count"], -1],
                },
            ]
        }
        assert all(
            layer["source"] == "wd-basemap-restaurant" for layer in block["layers"]
        )
        # icons from the row's min_zoom, names on the icon layer
        assert icons["minzoom"] == 15
        # the plate carries no floor (a selected place keeps its disc) and
        # its own band's filter without the gate (restaurants: the count)
        assert "minzoom" not in plate
        assert plate["filter"] == ["==", ["get", "count"], 1]
        # a family without a minor band: the minor plate matches NOTHING
        # (count is never -1) — never a selected main-band icon's cover
        assert _minor_plate["filter"] == ["==", ["get", "count"], -1]
        assert icons["filter"] == lib.POI_PRESENCE_SPECS["restaurant"].primary.filter()
        assert "labels" not in json.dumps([x["id"] for x in block["layers"]])
        # collision-aware: the icon yields and claims, sorted by importance
        assert "icon-allow-overlap" not in icons["layout"]
        assert "icon-ignore-placement" not in icons["layout"]
        assert icons["layout"]["icon-padding"] == lib._PRESENCE_ICON_PADDING
        assert icons["layout"]["symbol-sort-key"] == lib._poi_sort_key()
        assert icons["layout"]["text-optional"] is True
        # restaurants carry no presence name (the overlay keeps the labels):
        # the first zoom step that could show text lies beyond the map
        text_size = icons["layout"]["text-size"]
        assert text_size[:3] == ["step", ["zoom"], 0]
        assert min(text_size[3::2]) >= lib.NO_LABEL_ZOOM - 1
        assert icons["metadata"] == {"wd:placement": "street-labels"}
        assert icons["layout"]["icon-image"][1][1][1] == (
            "wd-sdf-restaurant:mono/amenity."
        )
        assert icons["layout"]["icon-image"][2][1] == (
            "wd-sdf-restaurant:mono/amenity.restaurant"
        )
        # the minor band of a family without one: never, matching nothing
        assert minor["minzoom"] == 24 and minor["filter"] == [
            "==",
            ["get", "count"],
            -1,
        ]
        # the plate: the overlay plate's contract
        paint = plate["paint"]
        assert paint["circle-color"] == "#ffffff"
        assert paint["circle-opacity"][2:] == [1, 0]
        assert paint["circle-stroke-opacity"][2:] == [1, 0]
        assert paint["circle-stroke-color"][1] == [
            "to-boolean",
            ["feature-state", "color"],
        ]

    def test_floors_follow_the_row_and_the_bindings(self) -> None:
        """The row's ``min_zoom`` is the primary band's floor; the minor
        band's floor and both label zooms are bindings."""
        block = _bound_presence(
            "health_and_emergency",
            label_min_zoom=13,
            primary_label_early_zoom=12,
            minor_min_zoom=14,
        )
        # the layers carry the floor: a source floor above the source's
        # maxzoom would be a spec violation (styl E013)
        assert "minzoom" not in block["sources"]["wd-basemap-health_and_emergency"]
        # (the selection plate and its twin carry no floor — the icons
        # and, since 2026-12-25, their hover plates do: a tap target exists
        # exactly where its icon draws)
        floors = {
            layer["id"]: layer["minzoom"]
            for layer in block["layers"]
            if "minzoom" in layer
        }
        assert floors == {
            "wd-basemap-health_and_emergency-icons": 13,
            "wd-basemap-health_and_emergency-hover": 13,
            "wd-basemap-health_and_emergency-minor-icons": 14,
            "wd-basemap-health_and_emergency-minor-hover": 14,
        }
        icons = next(
            layer
            for layer in block["layers"]
            if layer["id"] == "wd-basemap-health_and_emergency-icons"
        )
        assert icons["layout"]["text-size"][5] == 13
        low = binding.bind_style(
            lib.STYLE_TEMPLATES[(lib.POI_PRESENCE_TEMPLATE, FULL)],
            binding.effective_values(
                lib.STYLE_TEMPLATE_SCHEMAS[(lib.POI_PRESENCE_TEMPLATE, FULL)],
                lib.poi_presence_bindings("health_and_emergency"),
                binding.builtin_binding_values(
                    "health_and_emergency-presence", 9.0, None
                ),
            ),
        )
        assert {layer["id"]: layer for layer in low["layers"]}[
            "wd-basemap-health_and_emergency-icons"
        ]["minzoom"] == 9
        assert "minzoom" not in low["sources"]["wd-basemap-health_and_emergency"]

    def test_namespace_is_per_family(self) -> None:
        """Every layer id of one family's block starts with its own
        ``wd-basemap-<family>-`` and no other family's block uses it."""
        families = lib.POI_PRESENCE_FAMILIES
        blocks = {family: _bound_presence(family) for family in families}
        for family, block in blocks.items():
            prefix = f"wd-basemap-{family}-"
            ids = [layer["id"] for layer in block["layers"]]
            assert all(layer_id.startswith(prefix) for layer_id in ids), ids
            for other, other_block in blocks.items():
                if other != family:
                    assert not any(
                        layer_id.startswith(prefix)
                        for layer_id in (x["id"] for x in other_block["layers"])
                    )

    def test_tile_url_and_sprite_equal_the_overlays(self) -> None:
        """Same ``category_tree``, ``fields``, ``max_label_zoom``,
        ``cluster_max_zoom``, ``cache_ttl_days=1``, ``tile_extra_params``
        — and the same sprite id under the same URL: toggling the overlay
        reuses the tiles and the pack the presence already fetched."""
        for family in lib.POI_PRESENCE_FAMILIES:
            overlay = _bound(family, tile_extra_params="&importance_threshold=65")
            presence = _bound_presence(
                family, tile_extra_params="&importance_threshold=65"
            )
            presence_url = presence["sources"][f"wd-basemap-{family}"]["tiles"][0]
            assert presence_url == _tile_url(overlay, f"wd-{family}")
            assert "cache_ttl_days=1&importance_threshold=65" in presence_url
            assert (
                presence["sprite"]
                == overlay["sprite"]
                == [
                    {
                        "id": f"wd-sdf-{family}",
                        "url": "{{env:MARTIN_TILE_URL}}/sdf_sprite/" + family,
                    }
                ]
            )
            # and the seed's rows agree with the seed's overlay bindings
            assert (
                lib.poi_presence_bindings(family)["cluster_max_zoom"]
                == (lib.poi_bindings(family)["cluster_max_zoom"])
            )

    def test_bindings_and_families_are_seed_data(self) -> None:
        # tier A, then the seven low-tier families by rule (owner
        # 2026-12-27; the rule itself is pinned in test_poi_visibility)
        assert lib.POI_PRESENCE_FAMILIES == (
            "health_and_emergency",
            "outdoor_services",
            "restaurant",
            *lib.POI_LOW_TIER_FAMILIES,
        )
        for family in lib.POI_PRESENCE_FAMILIES[:3]:
            spec = lib.POI_PRESENCE_SPECS[family]
            values = lib.poi_presence_bindings(family)
            assert values == {
                "family": family,
                "sprite_collection": family,
                "category_tree": family,
                "cluster_max_zoom": lib.POI_BINDINGS[family]["cluster_max_zoom"],
                "max_label_zoom": lib.POI_BINDINGS[family]["max_label_zoom"],
                "tile_extra_params": lib.POI_BINDINGS[family]["tile_extra_params"],
                "label_min_zoom": spec.primary.label_min_zoom,
                "label_later_zoom": max(17, spec.primary.label_min_zoom + 1),
                "primary_label_early_zoom": spec.primary.early_label_zoom(),
                "primary_label_early_filter": spec.primary.early_label_filter(),
                "minor_label_early_zoom": (
                    spec.minor.early_label_zoom()
                    if spec.minor is not None
                    else lib.NEVER_ZOOM - 2
                ),
                "minor_label_early_filter": (
                    spec.minor.early_label_filter()
                    if spec.minor is not None
                    else list(lib.MATCHES_NOTHING)
                ),
                "primary_label_min_importance": spec.primary.label_min_importance,
                "minor_label_min_importance": (
                    spec.minor.label_min_importance if spec.minor is not None else 0
                ),
                "primary_filter": spec.primary.filter(),
                # the band's split without the gate — plate and twin
                "primary_plate_filter": spec.primary.plate_filter(),
                "primary_placement": spec.primary.placement,
                "minor_filter": (
                    spec.minor.filter()
                    if spec.minor is not None
                    else ["==", ["get", "count"], -1]
                ),
                "minor_plate_filter": (
                    spec.minor.plate_filter()
                    if spec.minor is not None
                    else ["==", ["get", "count"], -1]
                ),
                "minor_placement": (
                    spec.minor.placement if spec.minor is not None else "street-labels"
                ),
                "minor_min_zoom": spec.minor.min_zoom if spec.minor is not None else 24,
                "minor_label_min_zoom": (
                    spec.minor.label_min_zoom if spec.minor is not None else 23
                ),
                "minor_label_later_zoom": (
                    min(24, spec.minor.label_min_zoom + 1)
                    if spec.minor is not None
                    else 24
                ),
            }
        assert POI_PRESENCE_SLUGS == sorted(
            [
                "health_and_emergency-presence",
                "outdoor_services-presence",
                "restaurant-presence",
                *(f"{family}-presence" for family in lib.POI_LOW_TIER_FAMILIES),
            ]
        )
        # the low-tier rows: an empty main band (match nothing, never
        # reached), the overlay's band one zoom later in the minor band,
        # never named, the overlay's tile URL
        for family in lib.POI_LOW_TIER_FAMILIES:
            values = lib.poi_presence_bindings(family)
            overlay = lib.AMENITY_OVERLAYS[family]
            assert values["primary_filter"] == ["==", ["get", "count"], -1], family
            assert values["primary_plate_filter"] == ["==", ["get", "count"], -1]
            assert values["primary_placement"] == lib.PLACEMENT_KEEPER_BAND
            assert (
                values["minor_min_zoom"]
                == overlay.raw_min_zoom + lib.POI_LOW_TIER_PRESENCE_SHIFT[family]
            ), family
            # the band filter: the count, the (empty) kind condition, the gate
            spec = lib.POI_PRESENCE_SPECS[family]
            assert spec.minor is not None
            assert spec.minor.gate == lib._one_zoom_later(
                overlay.gate,
                lib.PRESENCE_ALL_RAW_CAP,
                lib.POI_LOW_TIER_PRESENCE_SHIFT[family],
            )
            assert values["minor_filter"] == spec.minor.filter()
            assert values["minor_placement"] == lib.PLACEMENT_STREET_LABELS
            assert values["minor_label_min_zoom"] == lib.NO_LABEL_ZOOM
            for key in lib.POI_TILE_BINDING_KEYS:
                assert values[key] == lib.poi_bindings(family)[key], (family, key)

    def test_presence_entries_carry_no_inert_keys(self) -> None:
        """Review nit: ``is_active`` on the presence seed entries was
        ignored by the writer (the column defaults to True)."""
        entries = [
            entry
            for entry in map_seed.LAYERS
            if entry["role"] == MapLayer.Role.presence
        ]
        assert {
            "transport-stops-presence",
            "accommodations-presence",
            *POI_PRESENCE_SLUGS,
        } <= {entry["slug"] for entry in entries}
        assert all("is_active" not in entry for entry in entries)

    def test_composition_order_below_the_keeper_band(self) -> None:
        """Blocks compose in the explicit serve order (transit, health,
        accommodations, outdoor, restaurant — the cross-family collision
        priority), the high tier directly below the keeper-label band, the
        low tier below the street labels."""
        from server.apps.basemaps.seed_lib import (
            PLACEMENT_BELOW_OVERLAYS,
            PLACEMENT_STREET_LABELS,
            PLACEMENT_TOP,
            accommodations_presence_style,
            compose_basemap_style,
            layer_placement,
            transport_presence_style,
        )

        blocks = {
            "accommodations-presence": accommodations_presence_style(),
            **{
                f"{family}-presence": _bound_presence(family)
                for family in lib.POI_PRESENCE_FAMILIES
            },
            "transport-stops-presence": transport_presence_style(),
        }
        doc = {
            "version": 8,
            "layers": [
                {
                    "id": "road_minor_label",
                    "type": "symbol",
                    "layout": {"text-field": "x"},
                },
                {"id": "place_peak_label_rank_3", "type": "symbol"},
                {"id": "place_point_label_rank_1", "type": "symbol"},
            ],
        }
        out = compose_basemap_style(
            doc, [blocks[slug] for slug in sorted(blocks, key=lib.presence_serve_key)]
        )
        ids = [layer["id"] for layer in out["layers"]]
        # the composer stacks the LOWEST priority first (a later layer is
        # placed first and wins a collision): the reverse serve order
        ordered = [
            blocks[slug]
            for slug in sorted(blocks, key=lib.presence_serve_key, reverse=True)
        ]
        every = [layer for block in ordered for layer in block["layers"]]
        low = [
            layer["id"]
            for layer in every
            if layer_placement(layer) == PLACEMENT_STREET_LABELS
        ]
        high = [
            layer["id"]
            for layer in every
            if layer_placement(layer)
            not in (
                PLACEMENT_STREET_LABELS,
                PLACEMENT_BELOW_OVERLAYS,
                PLACEMENT_TOP,
            )
        ]
        # the plain rail/metro halts ride just below the overlays' slot:
        # before the first keeper, after every high tier
        halts = [
            layer["id"]
            for layer in every
            if layer_placement(layer) == PLACEMENT_BELOW_OVERLAYS
        ]
        assert len(halts) == 4
        # the route-rich rail/metro stations ride the TOP tier: the end
        top = [
            layer["id"] for layer in every if layer_placement(layer) == PLACEMENT_TOP
        ]
        assert len(top) == 4
        assert ids[-len(top) :] == top
        ids = ids[: -len(top)]
        assert len(ids) == 1 + len(high) + len(low) + len(halts) + 2
        # the low tier sits below the street label (placed after it),
        # the high tier below the keeper band, the halts right under it,
        # the keepers before everything
        assert ids[: len(low)] == low
        assert ids[len(low)] == "road_minor_label"
        assert ids[1 + len(low) : 1 + len(low) + len(high)] == high
        assert ids[
            1 + len(low) + len(high) : 1 + len(low) + len(high) + len(halts)
        ] == (halts)
        assert ids[-2:] == ["place_peak_label_rank_3", "place_point_label_rank_1"]
        # collision priority: LATER in the list wins — transit stations
        # over hospitals over accommodations over the outdoor services
        assert (
            len(ids)  # the top tier (stations) follows every id above
            > ids.index("wd-basemap-health_and_emergency-icons")
            > ids.index("wd-basemap-accommodations-icons")
            > ids.index("wd-basemap-outdoor_services-icons")
        )
        # the composed manifest: every block's twins in composition order
        # (listed in DOCUMENT order: the top tier's twin last)
        composed = [
            entry
            for slug in sorted(blocks, key=lib.presence_serve_key, reverse=True)
            for entry in blocks[slug]["metadata"][lib.SELECTED_TWINS_METADATA_KEY]
        ]
        # (in DOCUMENT order: the halts' twin after every high-tier twin,
        # the top tier's twin last)
        assert out["metadata"][lib.SELECTED_TWINS_METADATA_KEY] == sorted(
            composed,
            key=lambda entry: {
                "wd-basemap-transit-stations-halts-selected-icon": 1,
                "wd-basemap-transit-stations-selected-icon": 2,
            }.get(entry["twin"], 0),
        )
        # the seven low-tier families first (the overlays' catalog order
        # reversed, each with both bands' twins), then tier A
        assert [
            entry["twin"] for entry in out["metadata"][lib.SELECTED_TWINS_METADATA_KEY]
        ][:18] == [
            f"wd-basemap-{family}-{band}selected-icon"
            for family in reversed(lib.POI_LOW_TIER_FAMILIES)
            for band in ("", "minor-")
        ] + [
            "wd-basemap-restaurant-selected-icon",
            "wd-basemap-restaurant-minor-selected-icon",
            "wd-basemap-outdoor_services-selected-icon",
            "wd-basemap-outdoor_services-minor-selected-icon",
        ]
        # twelve sprite packs (five + the seven families, each reusing its
        # overlay's pack id and URL), no duplicate id or URL
        sprites = out["sprite"]
        assert len(sprites) == 12
        assert len({s["id"] for s in sprites}) == 12
        assert len({s["url"] for s in sprites}) == 12


# ── dump_map_styles (no database) ──────────────────────────────────────


class TestDump:
    """Requirement "Template and bound-document validation", scenario "Dump
    writes bound documents without a database"; tasks 1.12/2.4/2.5."""

    def test_dump_writes_the_twenty_poi_files_bound(self, tmp_path: Path) -> None:
        _dump(tmp_path)
        for group in GROUPS:
            for profile in (FULL, SUBSET):
                path = tmp_path / f"{group}--medium--{profile}.json"
                assert path.is_file(), path
                text = path.read_text()
                document = json.loads(text)
                assert binding.canonical_json(document) == binding.canonical_json(
                    _bound(group, profile)
                ), (group, profile)
                # bound AND parameter-resolved: no token of either namespace
                assert "{{layer." not in text and "{{poi.icon_scale}}" not in text
                assert "{{env:MARTIN_TILE_URL}}" in text  # serve-time, not dump-time

    def test_dump_composes_the_bound_presence_blocks(self, tmp_path: Path) -> None:
        _dump(tmp_path)
        for slug in POI_PRESENCE_SLUGS:
            family = slug.removesuffix("-presence")
            document = json.loads((tmp_path / f"{slug}--medium--full.json").read_text())
            assert binding.canonical_json(document) == binding.canonical_json(
                _bound_presence(family)
            )
        for basemap in WODORE_BASEMAPS:
            document = json.loads(
                (tmp_path / f"{basemap}--high--full.json").read_text()
            )
            ids = [layer["id"] for layer in document["layers"]]
            for slug in POI_PRESENCE_SLUGS:
                family = slug.removesuffix("-presence")
                for band in ("", "minor-"):
                    for suffix in ("selected", "selected-icon", "icons"):
                        layer_id = f"wd-basemap-{family}-{band}{suffix}"
                        assert layer_id in ids, (basemap, layer_id)
                assert f"wd-basemap-{family}-labels" not in ids
            assert len(ids) == len(set(ids))  # no duplicate layer ids
            sprites = {s["id"] for s in document["sprite"]}
            assert {
                "wd-sdf-restaurant",
                "wd-sdf-health_and_emergency",
                "wd-sdf-outdoor_services",
            } <= sprites

    def test_presence_blocks_come_from_the_seed_table_in_serve_order(self) -> None:
        """The dump's blocks are the seed table's presence rows in the
        explicit serve order — so the dump stacks the families exactly as
        the serve path does."""
        from server.apps.basemaps.management.commands.map_seed import LAYERS

        assert [slug for slug, _style in _presence_blocks(LAYERS)] == [
            "transport-stops-presence",
            "health_and_emergency-presence",
            "accommodations-presence",
            "outdoor_services-presence",
            "restaurant-presence",
            *(f"{family}-presence" for family in lib.POI_LOW_TIER_FAMILIES),
        ]
        bound = dict(_presence_blocks(LAYERS))
        assert binding.canonical_json(
            strip_style_comments(bound["restaurant-presence"])
        ) == binding.canonical_json(_bound_presence("restaurant"))
        composed = lib.compose_basemap_style(
            {"layers": [{"id": "place_peak_label_rank_3", "type": "symbol"}]},
            [bound[slug] for slug in bound],
        )
        ids = [layer["id"] for layer in composed["layers"]]
        # the lowest-priority block first (automotive, its minor band —
        # the low tier leads), the keeper last
        assert ids[0] == "wd-basemap-automotive-minor-hover"
        assert ids[1] == "wd-basemap-automotive-minor-icons"
        # the route-rich rail/metro stations (top tier) close the style;
        # the plain halts sit right under the keeper here (no rank-≥15
        # labels in this document — their slot is the overlays')
        assert ids[-1] == "wd-basemap-transit-stations"
        assert ids[-5] == "place_peak_label_rank_3"
        assert ids[-9:-5] == [
            "wd-basemap-transit-stations-halts-hover",
            "wd-basemap-transit-stations-halts-selected",
            "wd-basemap-transit-stations-halts-selected-icon",
            "wd-basemap-transit-stations-halts",
        ]
        assert ids[-10] == "wd-basemap-transit-stops-selected-icon"

    def test_file_names_unchanged_and_the_gated_sample_untouched(
        self, tmp_path: Path
    ) -> None:
        """The dump's file set is the pre-conversion one (one file per row
        and profile, names unchanged); the gated sample is NOT a dump
        product, and a dump into the fixture directory leaves it alone
        (the committed authored basemaps are named by bare slug, the dump
        writes ``{slug}--{spec}--{profile}.json``)."""
        out = tmp_path / "out"
        _dump(out)
        names = {path.name for path in out.glob("*.json")}
        assert len(names) == 56  # 49 + the seven low-tier presences
        assert not any(name.startswith("poi-overlay-gated-sample") for name in names)
        assert "restaurant--medium--full.json" in names
        assert "transport-stops-presence--medium--full.json" in names
        assert all("--" in name for name in names)  # no bare-slug file
        styles = tmp_path / "styles"
        shutil.copytree(FIXTURES / "styles", styles)
        committed = {path.name: path.read_bytes() for path in styles.glob("*.json")}
        _dump(styles)
        for name, content in committed.items():
            assert (styles / name).read_bytes() == content, name  # untouched
        assert len(list(styles.glob("*.json"))) == len(committed) + 56

    def test_a_binding_that_cannot_be_bound_fails_the_dump(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from server.apps.basemaps.management.commands import (
            dump_map_styles as dump_module,
        )

        broken = {"missing_key": 1}

        def broken_document(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
            return dump_module._bind(
                "restaurant", 5, None, "poi-overlay", "full", broken
            )

        monkeypatch.setattr(dump_module, "_document", broken_document)
        with pytest.raises(CommandError, match="cannot be bound"):
            call_command(DumpCommand(), out="/tmp/never", stdout=io.StringIO())

    def test_an_unknown_template_fails_the_dump(self) -> None:
        from server.apps.basemaps.management.commands.dump_map_styles import _bind

        with pytest.raises(CommandError, match="does not define"):
            _bind("restaurant", 5, None, "no-such-template", "full", {})


def _dump(out: Path) -> None:
    call_command(DumpCommand(), out=str(out), stdout=io.StringIO())


# ── Reserved-prefix system check ───────────────────────────────────────


@pytest.mark.django_db
class TestReservedPrefixCheck:
    def test_clean_database_reports_nothing(self) -> None:
        from django.core.checks import Tags
        from django.core.checks.registry import registry

        assert (
            registry.run_checks(tags=[Tags.database], databases=[connection.alias])
            == []
        )

    def test_an_offending_parameter_is_reported(self) -> None:
        from django.core.checks import Tags
        from django.core.checks.registry import registry

        MapParameter.objects.create(slug="layer.slug", kind="number")
        MapParameter.objects.create(slug="poi.icon_scale", kind="number")
        problems = registry.run_checks(
            tags=[Tags.database], databases=[connection.alias]
        )
        assert [problem.id for problem in problems] == [
            basemaps_apps.RESERVED_PREFIX_CHECK_ID
        ]
        assert "layer.slug" in problems[0].msg
        # the command fails too — with the database checks included
        # (``SystemCheckError`` is a ``CommandError``)
        with pytest.raises((SystemExit, CommandError)):
            call_command("check", database=[connection.alias])

    def test_the_model_rejects_the_prefix_on_save(self) -> None:
        from django.core.exceptions import ValidationError

        with pytest.raises(ValidationError, match="reserved"):
            MapParameter(slug="layer.x", kind="number").clean()

    def test_a_database_without_the_table_is_skipped(
        self, django_assert_num_queries: Callable[[int], AbstractContextManager[None]]
    ) -> None:
        """`migrate` runs the database checks on an empty database, before
        its first migration: with no table there is nothing to report and
        no query to run (the migrate must not crash on the relation)."""
        from unittest.mock import patch

        MapParameter.objects.create(slug="layer.slug", kind="number")
        with (
            patch.object(connection.introspection, "table_names", return_value=[]),
            django_assert_num_queries(0),
        ):
            assert basemaps_apps.check_reserved_parameter_prefix() == []


# ── Digest-only writes (spec: no `modified` move) ──────────────────────

#: The SET clause of a digest-only UPDATE (its one parameter is inlined
#: by the ``pgtrigger.ignore`` wrapper).
_DIGEST_ONLY_CLAUSE = re.compile(r'"seed_digest" = \'[0-9a-f]{16}\'')


def _style_statements(queries: list[dict[str, str]]) -> list[str]:
    """The SQL of every INSERT/UPDATE on the two style-owning tables, in
    statement order (the tables are not told apart — :func:`_style_writes`
    pairs each with its verb and SET clause)."""
    found: list[str] = []
    for query in queries:
        sql = query["sql"]
        if 'basemaps_maplayer"' not in sql and "basemaps_mapstyletemplate" not in sql:
            continue
        upper = sql.upper()
        if "INSERT " in upper or "UPDATE " in upper:
            found.append(sql)
    return found


def _style_writes(queries: list[dict[str, str]]) -> list[tuple[str, str]]:
    """``(verb, SET clause)`` of every INSERT/UPDATE on the two style-owning
    tables — a digest-only UPDATE is sent UNDER ``pgtrigger.ignore`` and
    arrives prefixed (``SELECT set_config('pgtrigger.ignore', …); UPDATE
    …``), so the statement must not be required to START with UPDATE."""
    found: list[tuple[str, str]] = []
    for sql in _style_statements(queries):
        upper = sql.upper()
        if "UPDATE " in upper:
            found.append(("UPDATE", sql.split(" SET ", 1)[1].split(" WHERE ", 1)[0]))
        elif "INSERT " in upper:
            found.append(("INSERT", ""))
    return found


def _style_version(slug: str, profile: str = FULL) -> str:
    cache.clear()
    response = Client().get(f"/v1/map/layers/{slug}?profile={profile}")
    assert response.status_code == 200, response.content
    version: str = response.json()["style_version"]
    return version


_LONG_AGO = datetime(2020, 1, 1, tzinfo=timezone.utc)


def _pre_date_modified(model: type[Model], when: datetime) -> None:
    """Set ``modified`` on EVERY row of ``model`` to ``when``.

    The ``upd_mod`` trigger rewrites ``modified`` on any UPDATE — with
    ``now()``, the transaction timestamp, which inside one test is the
    same for every statement — so "the trigger fired" and "it was
    ignored" are indistinguishable by timestamps alone. Pre-dating the
    rows (the trigger ignored for this one setup statement, the very
    mechanism the seed uses) makes them distinguishable: a later write
    either leaves ``when`` in place or moves it to ``now()``.
    """
    with pgtrigger.ignore(*map_seed._modified_trigger_uris(model)):
        model.objects.update(modified=when)


@pytest.mark.django_db
class TestDigestOnlyWrites:
    """Spec "Seed ownership by content fingerprint": "recording a digest
    on an otherwise unchanged row SHALL NOT move its ``modified``
    timestamp (so no style token rotates)" — review SF2.

    Ordinary (transactional) tests on purpose: the alternative, a
    ``TransactionTestCase`` comparing autocommit timestamps, pays the
    whole-database TRUNCATE at teardown, which exceeds this project's
    15 s ``statement_timeout`` on a loaded host (the pre-existing
    teardown error of ``TestMigrationBothWays``) and leaves the test
    database dirty for every later run on it.
    """

    def test_a_digest_recorded_on_an_unchanged_row_keeps_modified(self) -> None:
        _seed()
        # a database from before the fingerprints: every digest blank
        # again, every row otherwise exactly what the seed writes
        MapLayer.objects.update(seed_digest="")
        MapStyleTemplate.objects.update(seed_digest="")
        _pre_date_modified(MapLayer, _LONG_AGO)
        _pre_date_modified(MapStyleTemplate, _LONG_AGO)
        before = _snapshot()
        assert all(row[5] == "" and row[2] == _LONG_AGO for row in before["layers"])
        assert all(row[5] == "" and row[3] == _LONG_AGO for row in before["templates"])
        tokens = {
            slug: _style_version(slug)
            for slug in ("restaurant", "huts", "wd-outdoor-base-mtk-hill")
        }
        tokens["restaurant-subset"] = _style_version("restaurant", SUBSET)

        with CaptureQueriesContext(connection) as queries:
            out = _seed()

        after = _snapshot()
        writes = _style_writes(queries.captured_queries)
        assert writes, "the digests must be recorded"
        # every write on the two style-owning tables is digest-only …
        assert [verb for verb, _clause in writes] == ["UPDATE"] * len(writes)
        # (the wrapper that prefixes the statement also inlines its
        # parameters: the one SET column is the digest, as a literal)
        assert all(
            re.fullmatch(r'"seed_digest" = \'[0-9a-f]{16}\'', clause)
            for _verb, clause in writes
        ), writes
        # … so nothing but the digest changed: same content, same `modified`
        # (the upd_mod trigger did not fire), digest recorded
        for was, now in zip(before["layers"], after["layers"], strict=True):
            assert now[:5] == was[:5]  # pk, slug, modified, style, bindings
            assert now[2] == _LONG_AGO and now[5] != ""
        for was, now in zip(before["templates"], after["templates"], strict=True):
            assert now[:5] == was[:5]  # pk, slug, profile, modified, document
            assert now[3] == _LONG_AGO and now[5] != ""
        # the report counts no style content as written
        assert "0 row(s) with style content written" in out
        assert "0 customized, 0 detached, 0 reclaimed" in out
        # and no served style token rotated
        assert {
            slug: _style_version(slug)
            for slug in ("restaurant", "huts", "wd-outdoor-base-mtk-hill")
        } | {"restaurant-subset": _style_version("restaurant", SUBSET)} == tokens
        # the next run is a plain no-op again
        snapshot = _snapshot()
        with CaptureQueriesContext(connection) as queries:
            _seed()
        assert _style_writes(queries.captured_queries) == []
        assert _snapshot() == snapshot

    def test_a_change_that_is_more_than_the_digest_still_moves_modified(
        self,
    ) -> None:
        """The exemption is exact: a write that changes anything else —
        here a non-style field on an otherwise digest-less row — is a
        real update (the trigger fires, the tokens rotate).

        The template digests are blanked too (confirmation review, test
        gap): the templates are written FIRST, each under
        ``pgtrigger.ignore``, so the huts write that follows pins that the
        ``upd_mod_*`` trigger is re-armed after an ignore block inside the
        write transaction — a trigger left ignored would have kept
        ``modified`` on the content write as well."""
        _seed()
        MapLayer.objects.update(seed_digest="")
        MapStyleTemplate.objects.update(seed_digest="")
        _pre_date_modified(MapLayer, _LONG_AGO)
        _pre_date_modified(MapStyleTemplate, _LONG_AGO)
        entry = _entry("huts")
        monkeypatched_name = "Huts, renamed in code"
        original = entry["name"]
        entry["name"] = monkeypatched_name
        try:
            with CaptureQueriesContext(connection) as queries:
                _seed()
        finally:
            entry["name"] = original
        # statement order on the style-owning tables: the three digest-only
        # template writes (the ignored trigger) …
        statements = _style_statements(queries.captured_queries)
        writes = _style_writes(queries.captured_queries)
        assert len(statements) == len(writes)
        template_writes = [
            i for i, sql in enumerate(statements) if "basemaps_mapstyletemplate" in sql
        ]
        assert len(template_writes) == MapStyleTemplate.objects.count() == 3
        assert all(
            _DIGEST_ONLY_CLAUSE.fullmatch(writes[i][1]) for i in template_writes
        ), writes
        for template in MapStyleTemplate.objects.all():
            assert template.seed_digest != ""  # recorded …
            assert template.modified == _LONG_AGO  # … without moving `modified`
        # … then the huts CONTENT writes (the entry and its subset variant
        # both take the new name), and nothing but digest-only writes around
        content = [
            i
            for i, (_verb, clause) in enumerate(writes)
            if not _DIGEST_ONLY_CLAUSE.fullmatch(clause)
        ]
        assert len(content) == 2, writes
        assert all(writes[i][0] == "UPDATE" for i in content)
        assert all(writes[i][1].startswith('"name" = ') for i in content)
        assert max(template_writes) < min(content)
        huts_rows = MapLayer.objects.filter(slug="huts", name=monkeypatched_name)
        assert huts_rows.count() == 2  # the rename was written, both rows …
        assert all(row.seed_digest != "" for row in huts_rows)
        assert all(
            row.modified > _LONG_AGO for row in huts_rows
        )  # … the trigger fired after the ignores
        assert _row("restaurant").modified == _LONG_AGO  # the others: digest-only


@pytest.mark.django_db
class TestDigestOnlyWritesUnit:
    """``_write_row`` itself: the trigger is ignored for a digest-only
    UPDATE and only for that (a real change still moves ``modified``)."""

    def test_digest_only_keeps_modified_and_other_writes_move_it(self) -> None:
        assert map_seed._modified_trigger_uris(MapStyleTemplate) == [
            "basemaps.MapStyleTemplate:upd_mod_148e92ba"
        ]
        assert map_seed._modified_trigger_uris(MapLayer) == [
            "basemaps.MapLayer:upd_mod_ad055038"
        ]
        template = MapStyleTemplate.objects.create(
            slug="digest-only",
            profile="full",
            version="26.4.4",
            document={"version": 8},
            bindings_schema=None,
        )

        # a real change: the trigger fires
        _pre_date_modified(MapStyleTemplate, _LONG_AGO)
        map_seed._write_row(template, {"seed_digest": "a" * 16, "name": "renamed"})
        renamed = MapStyleTemplate.objects.get(pk=template.pk)
        assert renamed.name == "renamed" and renamed.seed_digest == "a" * 16
        assert renamed.modified > _LONG_AGO

        # digest-only: the trigger is ignored, `modified` stays
        _pre_date_modified(MapStyleTemplate, _LONG_AGO)
        map_seed._write_row(renamed, {"seed_digest": "b" * 16})
        digest_only = MapStyleTemplate.objects.get(pk=template.pk)
        assert digest_only.seed_digest == "b" * 16
        assert digest_only.modified == _LONG_AGO

    def test_only_the_modified_stamping_trigger_is_ignored(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Review nit: the URIs handed to ``pgtrigger.ignore`` are the
        ``upd_mod_*`` triggers only — any other trigger registered on the
        model later keeps firing on a digest-only write (a bare
        ``pgtrigger.ignore()`` would silence every trigger)."""
        registered = list(getattr(MapStyleTemplate._meta, "triggers", []))
        assert all(trigger.name.startswith("upd_mod_") for trigger in registered)
        other = SimpleNamespace(name="protect_style_delete")
        monkeypatch.setattr(
            MapStyleTemplate._meta, "triggers", [*registered, other], raising=False
        )
        assert map_seed._modified_trigger_uris(MapStyleTemplate) == [
            "basemaps.MapStyleTemplate:upd_mod_148e92ba"
        ]
        monkeypatch.setattr(MapStyleTemplate._meta, "triggers", [other], raising=False)
        assert (
            map_seed._modified_trigger_uris(MapStyleTemplate) == []
        )  # → nothing to ignore, no bare ignore()


# ── The seeded catalog ─────────────────────────────────────────────────


def _entry(slug: str) -> dict[str, Any]:
    (found,) = [entry for entry in map_seed.LAYERS if entry["slug"] == slug]
    return found


def _patch_template(
    monkeypatch: pytest.MonkeyPatch,
    profile: str,
    mutate: Callable[[dict[str, Any]], dict[str, Any]],
    slug: str = lib.POI_OVERLAY_TEMPLATE,
) -> dict[str, Any]:
    """Change the SEED's template document — what a code change does."""
    key = (slug, profile)
    document = mutate(deepcopy(lib.STYLE_TEMPLATES[key]))
    monkeypatch.setitem(lib.STYLE_TEMPLATES, key, document)
    for definition in map_seed.STYLE_TEMPLATES:
        if (definition["slug"], definition["profile"]) == key:
            monkeypatch.setitem(definition, "document", document)
    return document


def _template(slug: str, profile: str) -> MapStyleTemplate:
    return MapStyleTemplate.objects.get(slug=slug, profile=profile)


#: A second user-facing knob a code change adds to the full POI template.
SECOND_KNOB_SLUG = "poi.label_scale"
SECOND_KNOB = "{{" + SECOND_KNOB_SLUG + "}}"
SECOND_KNOB_PARAMETER: dict[str, Any] = {
    "slug": SECOND_KNOB_SLUG,
    "kind": MapParameter.Kind.number,
    "label": "POI label size",
    "description": "",
    "default": 1,
    "constraints": {"min": 0.5, "max": 2, "step": 0.1},
}


def _with_second_knob(document: dict[str, Any]) -> dict[str, Any]:
    """A code-side change adding a parameter token: the first icon-size
    stop multiplies by the second knob instead of the shared one (same
    position, so every validator sees the shape it already accepts)."""
    text = json.dumps(document)
    assert lib.POI_ICON_SCALE_TOKEN in text
    return json.loads(text.replace(lib.POI_ICON_SCALE_TOKEN, SECOND_KNOB, 1))


def _inline_again(*, digests: bool, templateless: bool = True) -> None:
    """Rewrite the twenty POI rows to a pre-conversion state: the inline
    fixture documents. ``digests``: recorded as PR A's seed would have
    (over ``{"style": doc, "bindings": None}``); otherwise none (a
    database migrated from before the change)."""
    for group in GROUPS:
        for profile in (FULL, SUBSET):
            document = _fixture(group, profile)
            MapLayer.objects.filter(slug=group, spec="medium", profile=profile).update(
                style=document,
                style_template=None,
                style_bindings=None,
                version=STYLE_SPEC_VERSION if profile == FULL else SUBSET_REVISION,
                styl_ignored_rules=None,
                seed_digest=(
                    binding.content_digest(
                        binding.seeded_style_content(document, None, None)
                    )
                    if digests
                    else ""
                ),
            )
    if templateless:
        # PR A's catalog has no POI templates (the presence rows go with
        # the template they bind)
        MapLayer.objects.filter(slug__in=POI_PRESENCE_SLUGS).delete()
        MapStyleTemplate.objects.all().delete()


@pytest.mark.django_db
class TestSeededCatalog:
    """Requirement "Shared POI overlay templates" + "User-facing and
    admin-only knobs" on a seeded database."""

    def test_ten_groups_two_templates_and_the_rows_bind_them(self) -> None:
        _seed()
        templates = {(t.slug, t.profile): t for t in MapStyleTemplate.objects.all()}
        assert set(templates) == {
            ("poi-overlay", FULL),
            ("poi-overlay", SUBSET),
            ("poi-presence", FULL),
        }
        assert templates[("poi-overlay", FULL)].version == STYLE_SPEC_VERSION
        assert templates[("poi-overlay", SUBSET)].version == SUBSET_REVISION
        assert templates[("poi-presence", FULL)].version == STYLE_SPEC_VERSION
        for template in templates.values():
            assert template.seed_state() == "seeded"
            assert template.seed_digest == binding.content_digest(
                binding.template_seeded_content(
                    template.document, template.bindings_schema
                )
            )  # the fingerprint: document AND schema
        for group in GROUPS:
            for profile in (FULL, SUBSET):
                row = _row(group, profile)
                assert row.style is None, (group, profile)  # no inline document
                assert row.style_url is None
                assert row.style_template == templates[("poi-overlay", profile)]
                assert row.style_bindings == lib.poi_bindings(group, profile)
                assert row.version == ""  # the template's is reported
                assert row.rules_version == (
                    STYLE_SPEC_VERSION if profile == FULL else SUBSET_REVISION
                )
                assert row.seed_state() == "seeded"
                # the fingerprint: inline style, bindings AND the template (S4)
                assert row.seed_digest == binding.content_digest(
                    binding.seeded_style_content(
                        None,
                        lib.poi_bindings(group, profile),
                        (lib.POI_OVERLAY_TEMPLATE, profile),
                    )
                )
                assert row.seed_digest != binding.content_digest(
                    binding.seeded_style_content(
                        None, lib.poi_bindings(group, profile), None
                    )
                )
        # the shared knob: linked on the ten full rows, on no subset row
        full_links = set(
            MapLayer.objects.filter(
                style_template=templates[("poi-overlay", FULL)],
                layer_parameters__parameter__slug=lib.POI_ICON_SCALE_PARAM,
            ).values_list("slug", flat=True)
        )
        assert full_links == set(GROUPS)
        assert not MapLayer.objects.filter(
            style_template=templates[("poi-overlay", SUBSET)],
            layer_parameters__parameter__slug=lib.POI_ICON_SCALE_PARAM,
        ).exists()
        parameter = MapParameter.objects.get(slug=lib.POI_ICON_SCALE_PARAM)
        assert parameter.default == 1
        assert parameter.constraints == {"min": 0.5, "max": 2, "step": 0.1}

    def test_the_api_lists_the_knob_and_never_the_bindings(self) -> None:
        """Scenarios "Bindings are not in the API", "One shared parameter
        on ten layers", "Subset twin carries no inert knob"."""
        _seed()
        response = Client().get("/v1/map/layers")
        assert response.status_code == 200
        entries = {entry["slug"]: entry for entry in response.json()["data"]}
        for group in GROUPS:
            entry = entries[group]  # the catalog resolves the full row
            assert [p["slug"] for p in entry["parameters"]] == ["poi.icon_scale"]
            (knob,) = entry["parameters"]
            assert knob["kind"] == "number" and knob["default"] == 1
            assert knob["constraints"] == {"min": 0.5, "max": 2, "step": 0.1}
            assert entry["version"] == STYLE_SPEC_VERSION
            text = json.dumps(entry)
            assert "style_bindings" not in text and "category_tree" not in text
            assert "icon_root" not in text
        detail = Client().get("/v1/map/layers/restaurant").json()
        assert "style_bindings" not in json.dumps(detail)
        assert "cluster_max_zoom" not in json.dumps(detail)

    def test_the_served_type_filter_lists_the_hover_plates(self) -> None:
        """The catalog the frontend reads carries every overlay's hover id
        in its type filter's ``mapLayers`` — the frontend replaces the
        filter of each listed layer, so the plate is filtered together
        with the icon layers it lifts (owner 2026-12-25: a hidden-type
        place showed a plate on hover and stayed tappable)."""
        _seed()
        response = Client().get("/v1/map/layers")
        assert response.status_code == 200
        entries = {entry["slug"]: entry for entry in response.json()["data"]}
        for slug, prefix in (
            *((group, f"wd-{group}") for group in GROUPS),
            ("accommodations", "wd-accommodations"),
        ):
            (filt,) = entries[slug]["config"]["filters"]
            assert f"{prefix}-hover" in filt["mapLayers"], slug
            assert {f"{prefix}-clusters", prefix} <= set(filt["mapLayers"]), slug

    def test_served_documents_keep_the_layer_ids_and_carry_the_knob(self) -> None:
        """Scenarios "Layer ids unchanged" and "Tokenized document carries
        the shared knob"; the resolved document equals the fixture modulo
        the multiplier (serve-time parity)."""
        _seed()
        for group in GROUPS:
            tokenized = _served(group, query="&mode=tokenized")
            resolved = _served(group)
            ids = [layer["id"] for layer in resolved["layers"]]
            assert ids == [
                f"wd-{group}-hover",
                f"wd-{group}-clusters",
                f"wd-{group}-selected",
                f"wd-{group}-selected-icon",
                f"wd-{group}",
            ]
            assert resolved["metadata"]["wd:slot_layers"] == ids
            assert "{{layer." not in json.dumps(tokenized)
            assert json.dumps(tokenized).count(lib.POI_ICON_SCALE_TOKEN) == 24
            # serve-time parity: the resolved body is the fixture with the
            # multiplier resolved to its default
            assert binding.canonical_json(_comparable(resolved)) == (
                binding.canonical_json(_expected_full(group))
            )
            # the subset twin: literal ladders, no token
            subset = _served(group, SUBSET, "&mode=tokenized")
            assert lib.POI_ICON_SCALE_TOKEN not in json.dumps(subset)
            assert binding.canonical_json(_comparable(_served(group, SUBSET))) == (
                binding.canonical_json(_fixture(group, SUBSET))
            )

    def test_bindings_are_data(self) -> None:
        """Scenario "Bindings are data": a changed ``cluster_max_zoom`` on
        one row reaches its served document only and survives a re-seed."""
        _seed()
        row = _row("tourism")
        template = _template("poi-overlay", FULL)
        MapLayer.objects.filter(pk=row.pk).update(
            style_bindings={**lib.poi_bindings("tourism"), "cluster_max_zoom": 8}
        )
        assert "cluster_max_zoom=8" in _tile_url(_served("tourism"), "wd-tourism")
        finance = lib.POI_BINDINGS["finance"]["cluster_max_zoom"]
        assert f"cluster_max_zoom={finance}" in _tile_url(
            _served("finance"), "wd-finance"
        )
        template = _template("poi-overlay", FULL)
        out = _seed()
        row = _row("tourism")
        bindings = row.style_bindings
        assert bindings is not None and bindings["cluster_max_zoom"] == 8
        assert row.seed_state() == "customized"
        assert "customized — left untouched: tourism [medium/full]" in out
        assert template.seed_state() == "seeded"  # the edit was on the row
        assert "cluster_max_zoom=8" in _tile_url(_served("tourism"), "wd-tourism")


# ── Seed ownership by content fingerprint ──────────────────────────────


@pytest.mark.django_db
class TestOwnership:
    """Requirement "Seed ownership by content fingerprint" — the design D7
    matrix, one seeded catalog per test."""

    def test_no_op_run_writes_nothing_and_rotates_no_token(self) -> None:
        """Scenario "No-op run writes nothing": no MapLayer/MapStyleTemplate
        statement, no ``modified`` moves, every served token unchanged."""
        _seed()
        cache.clear()
        tokens = {
            slug: Client()
            .get(f"/v1/map/styles/{slug}.json?profile=full")
            .headers["X-Map-Style-Version"]
            for slug in ("restaurant", "huts", "wd-outdoor-base-mtk-hill")
        }
        catalog = Client().get("/v1/map/layers/restaurant").json()["style_version"]
        before = _snapshot()
        with CaptureQueriesContext(connection) as queries:
            out = _seed()
        assert _no_style_writes(queries.captured_queries) == []
        assert _snapshot() == before
        assert "Seed complete: 0 created, 0 updated" in out
        assert "3 unchanged" in out
        assert "0 customized, 0 detached, 0 reclaimed" in out
        assert "0 row(s) with style content written" in out
        assert "POI reference check" not in out  # nothing was digest-less
        cache.clear()
        assert {
            slug: Client()
            .get(f"/v1/map/styles/{slug}.json?profile=full")
            .headers["X-Map-Style-Version"]
            for slug in tokens
        } == tokens
        assert Client().get("/v1/map/layers/restaurant").json()["style_version"] == (
            catalog
        )

    def test_untouched_content_follows_the_seed(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Scenario "Untouched content follows the seed" + "Seed-time
        dynamic content still flows": a changed template document, a
        changed binding and a changed seed-time document (the transport
        palette) all reach untouched rows, digests re-recorded, nothing
        reported."""
        _seed()
        _patch_template(monkeypatch, FULL, _retint)
        tourism = _entry("tourism")
        monkeypatch.setitem(
            tourism,
            "style_bindings",
            {**lib.poi_bindings("tourism"), "cluster_max_zoom": 8},
        )
        original = lib.transport_style
        monkeypatch.setattr(
            lib, "transport_style", lambda colors=None: _retint(original(colors))
        )
        out = _seed()
        template = _template("poi-overlay", FULL)
        assert "#fcfcfc" in json.dumps(template.document)
        assert template.seed_state() == "seeded"
        assert template.seed_digest == binding.content_digest(
            binding.template_seeded_content(template.document, template.bindings_schema)
        )
        row = _row("tourism")
        bindings = row.style_bindings
        assert bindings is not None and bindings["cluster_max_zoom"] == 8
        assert row.seed_state() == "seeded"
        assert "cluster_max_zoom=8" in _tile_url(_served("tourism"), "wd-tourism")
        transport = _row("transport-stops")
        assert transport.style is not None
        assert "#fcfcfc" in json.dumps(transport.style)
        assert transport.seed_state() == "seeded"
        assert "0 customized, 0 detached, 0 reclaimed" in out
        # tourism's bindings and the transport full row's palette document;
        # the subset twin's builder was not patched and stayed untouched
        assert "Seed complete: 0 created, 2 updated" in out
        assert "0 created, 1 updated, 2 unchanged" in out  # the templates

    def test_hand_edits_survive_a_reseed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Scenario "Hand edit survives a re-seed" — a template document,
        a seeded row's inline style and a seeded row's bindings — and
        "Non-style fields stay seed-owned": the seed definition changes
        everywhere, the edits stay, the run names every row."""
        _seed()
        template = _template("poi-overlay", FULL)
        edited_template = json.loads(
            json.dumps(template.document).replace("#718096", "#112233")
        )
        MapStyleTemplate.objects.filter(pk=template.pk).update(document=edited_template)
        restaurant = _row("restaurant")
        MapLayer.objects.filter(pk=restaurant.pk).update(
            style_bindings={**lib.poi_bindings("restaurant"), "cluster_max_zoom": 6}
        )
        huts = _row("huts")
        assert huts.style is not None
        edited_huts = json.loads(json.dumps(huts.style).replace("#ffffff", "#eeeeee"))
        MapLayer.objects.filter(pk=huts.pk).update(
            style=edited_huts, name="Hand-written name"
        )
        # the seed changes too (it must not win)
        _patch_template(monkeypatch, FULL, _retint)
        monkeypatch.setitem(
            _entry("restaurant"),
            "style_bindings",
            {**lib.poi_bindings("restaurant"), "cluster_max_zoom": 10},
        )
        monkeypatch.setitem(_entry("huts"), "style", _retint(lib.HUTS_STYLE))
        out = _seed()

        template = _template("poi-overlay", FULL)
        assert template.document == edited_template
        assert template.seed_state() == "customized"
        assert "style template customized — left untouched: poi-overlay [full]" in out
        restaurant = _row("restaurant")
        bindings = restaurant.style_bindings
        assert bindings is not None and bindings["cluster_max_zoom"] == 6
        assert restaurant.seed_state() == "customized"
        assert "cluster_max_zoom=6" in _tile_url(_served("restaurant"), "wd-restaurant")
        assert "#112233" in json.dumps(_served("restaurant"))  # the edit serves
        huts = _row("huts")
        assert huts.style == edited_huts
        assert huts.name == "Huts"  # non-style fields stay seed-owned
        assert huts.seed_state() == "customized"
        assert "customized — left untouched: huts [medium/full]" in out
        assert "customized — left untouched: restaurant [medium/full]" in out
        assert "0 detached, 0 reclaimed" in out
        # the other rows were not touched by the run at all
        assert _row("finance").seed_state() == "seeded"

    def test_customized_bindings_survive_a_template_gaining_a_parameter(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Review SF2: a curator customized a row's bindings, then the seed's
        template gains a parameter token. The row stays bound (customized,
        its bindings kept) and serves the NEW template — so the run links
        the new parameter on it like on every owned row. The run used to
        plan the row's links from its stored (old) document, the gate then
        failed the new document on the unlinked token, and only
        --force-styles (which drops the curator's bindings) got through."""
        _seed()
        customized = {**lib.poi_bindings("restaurant"), "cluster_max_zoom": 6}
        MapLayer.objects.filter(pk=_row("restaurant").pk).update(
            style_bindings=customized
        )
        monkeypatch.setattr(
            map_seed, "PARAMETERS", [*PARAMETERS, SECOND_KNOB_PARAMETER]
        )
        _patch_template(monkeypatch, FULL, _with_second_knob)
        out = _seed()

        assert SECOND_KNOB in json.dumps(_template("poi-overlay", FULL).document)
        row = _row("restaurant")
        assert row.style_bindings == customized
        assert row.seed_state() == "customized"
        assert "customized — left untouched: restaurant [medium/full]" in out
        # the new knob is linked on every full POI row — the customized one
        # included — and resolves in the served document
        linked = MapLayerParameter.objects.filter(
            parameter__slug=SECOND_KNOB_SLUG
        ).values_list("layer__slug", "layer__profile")
        assert sorted(linked) == sorted((group, FULL) for group in GROUPS)
        served = _served("restaurant")
        assert SECOND_KNOB not in json.dumps(served)
        assert "cluster_max_zoom=6" in _tile_url(served, "wd-restaurant")

    def test_a_curator_row_without_the_new_link_names_the_remedy(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The same template change with a CURATOR row bound to it (a slug
        the seed does not define): the seed never manages its links, so
        the gate fails — naming the row, the NEW token and what to do."""
        _seed()
        template = _template("poi-overlay", FULL)
        curator = MapLayer.objects.create(
            slug="curator-poi",
            spec="medium",
            profile=FULL,
            role=MapLayer.Role.overlay,
            style_template=template,
            style_bindings=lib.poi_bindings("restaurant"),
        )
        # the curator linked the knob of the day in the admin — only the
        # token the template GAINS is unknown to the row
        MapLayerParameter.objects.create(
            layer=curator,
            parameter=MapParameter.objects.get(slug=lib.POI_ICON_SCALE_PARAM),
        )
        monkeypatch.setattr(
            map_seed, "PARAMETERS", [*PARAMETERS, SECOND_KNOB_PARAMETER]
        )
        _patch_template(monkeypatch, FULL, _with_second_knob)
        with pytest.raises(CommandError) as excinfo:
            _seed()
        message = str(excinfo.value)
        assert "curator-poi [medium/full] ← poi-overlay [full]" in message
        assert f"Unknown parameter token(s): {SECOND_KNOB}" in message
        assert "link the parameter on the row (admin) or detach the row" in message
        # the seed rows' own messages carry no curator remedy (none fail)
        assert "restaurant [medium/full]" not in message
        # nothing style-related was written: the template is still the old one
        assert SECOND_KNOB not in json.dumps(_template("poi-overlay", FULL).document)

    def test_a_row_rebound_to_another_template_is_reported(self) -> None:
        """A seed row a curator re-bound to another template is left alone
        and REPORTED as customized; --force-styles takes it back and
        reports it as reclaimed. Since review round 3 (S4) this follows
        from the fingerprint alone — it names the template the row binds,
        so a re-bound row no longer hashes to its recorded digest (it used
        to pass as owned and vanish from the report, back when only a
        special case caught it)."""
        _seed()
        seeded = _template("poi-overlay", FULL)
        other = MapStyleTemplate.objects.create(
            slug="curator-poi",
            profile=FULL,
            name="Curator POI",
            version=seeded.version,
            document=deepcopy(seeded.document),
            bindings_schema=deepcopy(seeded.bindings_schema),
            styl_ignored_rules=seeded.styl_ignored_rules,
        )
        MapLayer.objects.filter(pk=_row("restaurant").pk).update(style_template=other)
        out = _seed()
        assert _row("restaurant").style_template_id == other.pk
        assert "customized — left untouched: restaurant [medium/full]" in out
        out = _seed(force_styles=True)
        assert _row("restaurant").style_template_id == seeded.pk
        assert "reclaimed (--force-styles): restaurant [medium/full]" in out

    def test_a_schema_only_template_edit_survives_a_reseed(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Review nit: the template fingerprint covers ``bindings_schema``
        too. A schema-only admin edit (a description, a narrowed range)
        changes what the bound rows may serve as much as a document
        edit — it makes the row customized: reported and left untouched
        as a whole row, where the document-only fingerprint used to let
        the next seed revert it silently."""
        _seed()
        template = _template("poi-overlay", FULL)
        schema = template.binding_schema()
        schema["cluster_max_zoom"] = {
            **schema["cluster_max_zoom"],
            "max": 17,
            "description": "Curator's note: never above 17",
        }
        MapStyleTemplate.objects.filter(pk=template.pk).update(bindings_schema=schema)
        assert _template("poi-overlay", FULL).seed_state() == "customized"
        # the seed definition changes in code — document AND schema
        _patch_template(monkeypatch, FULL, _retint)
        key = (lib.POI_OVERLAY_TEMPLATE, FULL)
        seed_schema = lib.STYLE_TEMPLATE_SCHEMAS[key]
        monkeypatch.setitem(
            seed_schema,
            "cluster_max_zoom",
            {**seed_schema["cluster_max_zoom"], "max": 18, "description": "Seed"},
        )
        out = _seed()
        kept = _template("poi-overlay", FULL)
        assert kept.bindings_schema == schema  # the edit is intact …
        assert "#ffffff" in json.dumps(kept.document)  # … and so is the rest of the row
        assert kept.seed_state() == "customized"
        assert "style template customized — left untouched: poi-overlay [full]" in out
        # the rows bound to it still serve (the stored schema is theirs)
        tourism = lib.POI_BINDINGS["tourism"]["cluster_max_zoom"]
        assert f"cluster_max_zoom={tourism}" in _tile_url(
            _served("tourism"), "wd-tourism"
        )

    def test_detached_rows_survive_and_force_reattaches(self) -> None:
        """Scenarios "Detached row survives a re-seed" and "Force
        re-attaches and reclaims"."""
        _seed()
        utilities = _row("utilities")
        template = utilities.style_template
        assert template is not None
        document = utilities.effective_style()
        assert document is not None
        MapLayer.objects.filter(pk=utilities.pk).update(
            style=document,
            version=template.version,
            styl_ignored_rules=["E777"],  # the admin's own, kept like the rest
            style_template=None,
            style_bindings=None,
        )
        # the subset twin too: its bound document IS the committed reference
        # fixture — a seed cannot tell it from an older release's seed by
        # content, only by the digest mismatch the detach leaves behind
        subset = _row("restaurant", SUBSET)
        subset_template = subset.style_template
        assert subset_template is not None
        subset_document = subset.effective_style()
        assert subset_document is not None
        MapLayer.objects.filter(pk=subset.pk).update(
            style=strip_style_comments(subset_document),
            version=subset_template.version,
            style_template=None,
            style_bindings=None,
        )
        # a customized template and a customized binding join the reclaim
        MapStyleTemplate.objects.filter(pk=template.pk).update(
            document=json.loads(
                json.dumps(template.document).replace("#718096", "#445566")
            )
        )
        MapLayer.objects.filter(slug="restaurant", profile=FULL).update(
            style_bindings={**lib.poi_bindings("restaurant"), "cluster_max_zoom": 6}
        )
        out = _seed()
        utilities = _row("utilities")
        assert utilities.style == document  # the admin's document
        assert utilities.version == STYLE_SPEC_VERSION
        assert utilities.styl_ignored_rules == ["E777"]
        assert not utilities.is_bound
        assert "detached — left untouched: utilities [medium/full]" in out
        assert "detached — left untouched: restaurant [medium/subset]" in out
        assert _row("restaurant", SUBSET).style == strip_style_comments(subset_document)
        assert not _row("restaurant", SUBSET).is_bound
        assert _template("poi-overlay", FULL).seed_state() == "customized"
        assert "customized — left untouched: restaurant [medium/full]" in out
        assert "1 customized, 2 detached, 0 reclaimed" in out
        # the detached row serves its own document (the last bound one)
        assert binding.canonical_json(_comparable(_served("utilities"))) == (
            binding.canonical_json(_resolved(document))
        )

        out = _seed(force_styles=True)
        utilities = _row("utilities")
        assert utilities.style is None and utilities.is_bound
        assert utilities.version == ""
        assert utilities.styl_ignored_rules is None
        assert utilities.style_bindings == lib.poi_bindings("utilities")
        assert utilities.seed_state() == "seeded"
        template = _template("poi-overlay", FULL)
        assert template.seed_state() == "seeded"  # reclaimed with the seed
        assert "#718096" in json.dumps(template.document)
        restaurant = _row("restaurant")
        assert restaurant.style_bindings == lib.poi_bindings("restaurant")
        assert restaurant.seed_state() == "seeded"
        # only the rows that HAD been left untouched are "reclaimed"
        assert sorted(line for line in out.splitlines() if line.startswith("  ↺")) == [
            "  ↺ reclaimed (--force-styles): restaurant [medium/full]",
            "  ↺ reclaimed (--force-styles): restaurant [medium/subset]",
            "  ↺ reclaimed (--force-styles): utilities [medium/full]",
            "  ↺ style template reclaimed (--force-styles): poi-overlay [full]",
        ]
        assert _row("restaurant", SUBSET).is_bound
        assert "0 customized, 0 detached, 3 reclaimed" in out
        # and the next plain run is a no-op again
        before = _snapshot()
        with CaptureQueriesContext(connection) as queries:
            out = _seed()
        assert _no_style_writes(queries.captured_queries) == []
        assert _snapshot() == before
        assert "0 customized, 0 detached, 0 reclaimed" in out

    def test_first_run_claims_and_reports_reference_differences(self) -> None:
        """Scenario "First run claims as today and reports reference
        differences": a database from before the change (no digests) is
        written and claimed; POI rows whose stored document differs from
        the reference fixture are counted and named — never refused."""
        _seed()
        _inline_again(digests=False)
        # a real hand edit …
        MapLayer.objects.filter(slug="restaurant", profile=FULL).update(
            style=json.loads(
                json.dumps(_fixture("restaurant", FULL)).replace("#718096", "#abcdef")
            )
        )
        # … and a comment-only difference, which is none (comments stripped)
        commented = {"//#note": "hand comment", **_fixture("tourism", SUBSET)}
        MapLayer.objects.filter(slug="tourism", profile=SUBSET).update(style=commented)
        assert _row("restaurant").style is not None
        out = _seed()
        for group in GROUPS:
            for profile in (FULL, SUBSET):
                row = _row(group, profile)
                assert row.is_bound and row.style is None
                assert row.seed_state() == "seeded"
        assert "1 of 20 digest-less row(s) differ from the reference fixture" in out
        differences = [
            line for line in out.splitlines() if "differs from the reference" in line
        ]
        assert differences == [
            (
                "  ⚠ differs from the reference fixture: restaurant [medium/full] — "
                "hand edit, or seeded by an older release? (claimed, as every "
                "deploy does today)"
            )
        ]
        assert "0 customized, 0 detached, 0 reclaimed" in out
        assert "20 claimed (no digest recorded)" in out

    def test_converting_run_binds_rows_seeded_inline_with_digests(self) -> None:
        """The deploy path PR A → PR B/C: PR A's seed recorded digests on
        the inline rows; the converting run binds every untouched row,
        records the new digests and reports nothing to re-apply."""
        _seed()
        _inline_again(digests=True)
        out = _seed()
        assert MapStyleTemplate.objects.count() == 3  # the templates come first
        for group in GROUPS:
            for profile in (FULL, SUBSET):
                row = _row(group, profile)
                assert row.is_bound and row.seed_state() == "seeded"
                assert row.version == ""
        for slug in POI_PRESENCE_SLUGS:
            assert MapLayer.objects.get(slug=slug).is_bound
        assert "0 customized, 0 detached, 0 reclaimed" in out
        # the converting-run report: every untouched row is CLAIMED (its
        # digest still matched) and bound — not a digest-less first run
        assert ", 20 claimed (no digest recorded)," in out
        assert "POI reference check" not in out
        assert binding.canonical_json(_comparable(_served("restaurant", SUBSET))) == (
            binding.canonical_json(_fixture("restaurant", SUBSET))
        )

    def test_stored_bound_rows_with_an_inline_seed_definition_are_claimed(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A rollback / redeploy: the seed definitions are inline again;
        the stored bound rows are claimed like a first run (no digest
        protects them, ``--force-styles`` is not needed)."""
        _seed()
        MapLayer.objects.filter(slug="tourism", profile=FULL).update(
            style_bindings={**lib.poi_bindings("tourism"), "cluster_max_zoom": 6}
        )
        for group in GROUPS:
            entry = _entry(group)
            (variant,) = entry["variants"]
            for target, profile in ((entry, FULL), (variant, SUBSET)):
                monkeypatch.setitem(target, "style", _fixture(group, profile))
                monkeypatch.delitem(target, "style_bindings")
                monkeypatch.delitem(target, "style_template")
                monkeypatch.setitem(
                    target,
                    "version",
                    STYLE_SPEC_VERSION if profile == FULL else SUBSET_REVISION,
                )
        monkeypatch.setattr(
            map_seed,
            "STYLE_TEMPLATES",
            [d for d in STYLE_TEMPLATES if d["slug"] == lib.POI_PRESENCE_TEMPLATE],
        )
        out = _seed()
        for group in GROUPS:
            for profile in (FULL, SUBSET):
                row = _row(group, profile)
                assert not row.is_bound and row.style_bindings is None
                assert row.style == _fixture(group, profile)
                assert row.version == (
                    STYLE_SPEC_VERSION if profile == FULL else SUBSET_REVISION
                )
                assert row.seed_state() == "seeded"
        assert MapStyleTemplate.objects.count() == 3  # the seed never deletes
        assert "20 claimed (no digest recorded)" in out
        assert "0 customized, 0 detached, 0 reclaimed" in out

    def test_customized_template_keeps_its_bound_rows_consistent(self) -> None:
        """Scenario "Customized template keeps its bound rows consistent"
        and "A token-less row gets no inert knob"."""
        _seed()
        full = _template("poi-overlay", FULL)
        subset = _template("poi-overlay", SUBSET)
        # the admin customized BOTH templates: the full one gained a key
        # (defaulted) and baked the multiplier; the subset twin gained a
        # knob of its own
        full_document = _gain_key(deepcopy(full.document))
        full_schema: dict[str, dict[str, Any]] = {
            **full.binding_schema(),
            "extra": {"type": "json", "default": [0, -1]},
        }
        subset_document = deepcopy(subset.document)
        subset_document["layers"][0]["layout"]["icon-size"] = [
            "interpolate",
            ["linear"],
            ["zoom"],
            7,
            ["*", 0.162, lib.POI_ICON_SCALE_TOKEN],
            20,
            ["*", 0.756, lib.POI_ICON_SCALE_TOKEN],
        ]
        MapStyleTemplate.objects.filter(pk=full.pk).update(
            document=full_document, bindings_schema=full_schema
        )
        MapStyleTemplate.objects.filter(pk=subset.pk).update(document=subset_document)
        # the seed's binding key set changed: a key the stored schema does
        # not declare …
        entry = _entry("tourism")
        seed_bindings = entry["style_bindings"]
        entry["style_bindings"] = {**seed_bindings, "brand_new": 1}
        # … and every link is gone; the admin re-linked the knob on ONE
        # subset row whose edited template uses it
        parameter = MapParameter.objects.get(slug=lib.POI_ICON_SCALE_PARAM)
        MapLayerParameter.objects.filter(layer__slug__in=GROUPS).delete()
        MapLayerParameter.objects.create(
            layer=_row("restaurant", SUBSET), parameter=parameter
        )
        try:
            out = _seed()
            # owned rows: the seed's declared keys are written — the
            # undeclared one is not — and the row stays "seeded"
            for group in GROUPS:
                row = _row(group)
                assert row.style_bindings == lib.poi_bindings(group), group
                assert row.seed_state() == "seeded", group
            assert "brand_new" not in (_row("tourism").style_bindings or {})
            # the customized template is left untouched as a whole
            full = _template("poi-overlay", FULL)
            assert full.document == full_document
            assert full.binding_schema() == full_schema
            assert full.seed_state() == "customized"
            assert (
                "style template customized — left untouched: poi-overlay [full]" in out
            )
            assert "1 unchanged, 2 customized" in out
            # the token rule: full rows — the stored template is token-less,
            # so the seed's link is not created (no inert knob); subset rows
            # — the seed lists no parameter, but the token the edited subset
            # template references is linked on EVERY bound row (the one link
            # the admin had made is kept, the nine missing ones are added)
            assert not MapLayerParameter.objects.filter(
                layer__profile=FULL, layer__slug__in=GROUPS
            ).exists()
            assert set(
                MapLayerParameter.objects.filter(
                    layer__profile=SUBSET, layer__slug__in=GROUPS
                ).values_list("layer__slug", flat=True)
            ) == set(GROUPS)

            # a REQUIRED key the stored template needs and the seed does not
            # provide: the owned rows lack it — the run fails BEFORE any
            # style write, naming the rows and the key
            full_schema["extra"] = {"type": "json"}  # the admin drops the default
            MapStyleTemplate.objects.filter(pk=full.pk).update(
                bindings_schema=full_schema
            )
            before = _snapshot()
            with pytest.raises(
                CommandError,
                match=r"restaurant \[medium/full\] ← poi-overlay \[full\]: extra: "
                "required binding missing",
            ):
                _seed()
            assert _snapshot() == before
            # the admin fills the key on nine rows by hand (customized rows
            # the seed leaves alone); finance still lacks it
            for group in GROUPS:
                if group != "finance":
                    MapLayer.objects.filter(slug=group, profile=FULL).update(
                        style_bindings={
                            **lib.poi_bindings(group),
                            "extra": [0, -1],
                        }
                    )
            before = _snapshot()  # the nine hand-filled rows included
            with pytest.raises(
                CommandError,
                match=r"finance \[medium/full\] ← poi-overlay \[full\]: extra: "
                "required binding missing",
            ):
                _seed()
            assert _snapshot() == before
            MapLayer.objects.filter(slug="finance", profile=FULL).update(
                style_bindings={**lib.poi_bindings("finance"), "extra": [0, -1]}
            )
            out = _seed()
        finally:
            entry["style_bindings"] = seed_bindings

        # the hand-filled rows are customized — untouched, their value kept
        for group in GROUPS:
            row = _row(group)
            bindings = row.style_bindings
            assert bindings is not None and bindings["extra"] == [0, -1], group
            assert "brand_new" not in bindings, group
            assert row.seed_state() == "customized", group
        gaps = [line for line in out.splitlines() if "no longer provides" in line]
        assert len(gaps) == 10
        assert {line.split(":")[0].split("ℹ ")[1] for line in gaps} == {
            f"{group} [medium/full]" for group in GROUPS
        }
        assert "needs the binding 'extra', which the seed no longer provides" in gaps[0]
        assert "10 customized" in out.split("Style ownership")[1]

    def test_two_phase_gate_aborts_before_any_style_write(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Scenario "Seed fails before any style write": a template ×
        binding document that fails validation (here: the subset template
        gains a full-profile-only layer) aborts the run naming the
        template and the rows — on a fresh database nothing is written,
        on a seeded one nothing changes, not even the valid changes."""
        _patch_template(monkeypatch, SUBSET, _add_fill_layer)
        _patch_template(monkeypatch, FULL, _retint)  # a valid change
        with pytest.raises(CommandError) as excinfo:
            _seed()
        message = str(excinfo.value)
        assert "nothing style-related was written" in message
        assert "restaurant [medium/subset] ← poi-overlay [subset]" in message
        assert "layer type 'fill'" in message
        assert MapLayer.objects.count() == 0
        assert MapStyleTemplate.objects.count() == 0
        assert MapParameter.objects.filter(slug=lib.POI_ICON_SCALE_PARAM).exists()

        monkeypatch.undo()
        _seed()
        before = _snapshot()
        monkeypatch.setitem(_entry("huts"), "style", {**lib.HUTS_STYLE, "version": 9})
        _patch_template(monkeypatch, FULL, _retint)  # valid — must not land either
        with pytest.raises(CommandError, match="nothing style-related") as excinfo:
            _seed()
        assert "huts [medium/full]" in str(excinfo.value)
        assert "style version must be 8, got 9" in str(excinfo.value)
        assert _snapshot() == before

    def test_gate_rejects_an_undeclared_binding_token_in_a_template(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _patch_template(
            monkeypatch,
            FULL,
            lambda document: {**deepcopy(document), "name": "{{layer.nope}}"},
        )
        with pytest.raises(CommandError, match="undeclared binding key.*nope"):
            _seed()
        assert MapStyleTemplate.objects.count() == 0

    def test_reserved_parameter_prefix_fails_before_any_write(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            map_seed,
            "PARAMETERS",
            [
                *PARAMETERS,
                {
                    "slug": "layer.x",
                    "kind": MapParameter.Kind.number,
                    "label": "x",
                    "description": "",
                    "default": 1,
                    "constraints": None,
                },
            ],
        )
        with pytest.raises(CommandError, match="reserved 'layer.' prefix: layer.x"):
            _seed()
        assert not MapParameter.objects.filter(slug="layer.x").exists()
        assert MapLayer.objects.count() == 0

    def test_tile_extra_params_hook_reaches_both_documents(self) -> None:
        """Scenario "Tile-parameter hook" (bound through the ORM, as an
        admin would) and the seed-side rule: a binding naming a
        non-forwarded cluster parameter fails the seed naming it."""
        _seed()
        baseline = {
            profile: _served("health_and_emergency", profile)
            for profile in (FULL, SUBSET)
        }
        bindings = {
            **lib.poi_bindings("health_and_emergency"),
            "cluster_max_zoom": 9,
            "tile_extra_params": "&importance_threshold=65",
        }
        MapLayer.objects.filter(slug="health_and_emergency", profile=FULL).update(
            style_bindings=bindings
        )
        MapLayer.objects.filter(slug="health_and_emergency", profile=SUBSET).update(
            style_bindings={
                **lib.poi_bindings("health_and_emergency", "subset"),
                "cluster_max_zoom": 9,
                "tile_extra_params": "&importance_threshold=65",
                "icon_root": "wd-health_and_emergency",
            }
        )
        for profile in (FULL, SUBSET):
            served = _served("health_and_emergency", profile)
            url = _tile_url(served, "wd-health_and_emergency")
            assert url.endswith(
                "&cluster_max_zoom=9&cache_ttl_days=1&importance_threshold=65"
            )
            # "nothing else changed": the documents differ in that URL only
            assert _without_tile_url(_comparable(served)) == _without_tile_url(
                _comparable(baseline[profile])
            )
        # the seed refuses a binding the frontend cannot forward
        entry = _entry("utilities")
        seed_bindings = entry["style_bindings"]
        entry["style_bindings"] = {
            **seed_bindings,
            "tile_extra_params": "&cluster_low_zoom_offset=4",
        }
        before = _snapshot()
        try:
            with pytest.raises(CommandError, match="cluster_low_zoom_offset"):
                _seed()
        finally:
            entry["style_bindings"] = seed_bindings
        assert _snapshot() == before

    # ── review round 3 ──────────────────────────────────────────────────

    def test_editor_number_form_is_not_a_customization(self) -> None:
        """Review round 3, B1: the admin editor's JSON round-trip stores every
        integral float as an integer (``huts [medium/full]`` carries 24). A
        stored document that differs from the seed in number FORM only is
        the seed's — never rewritten, never reported customized — in every
        state the bug hit: a digest-less row, a row with the current
        fingerprint, and ``--force-styles`` on a row whose fingerprint the
        pre-fix seed recorded over the float form."""
        _seed()
        huts = _row("huts")
        seeded_form = huts.style
        assert seeded_form is not None and huts.seed_state() == "seeded"
        editor_form = _editor_form(seeded_form)
        assert editor_form == seeded_form  # Python's == hides it (5 == 5.0) …
        assert json.dumps(editor_form) != json.dumps(seeded_form)  # … the form differs
        assert _strict_digest(seeded_form) != _strict_digest(editor_form)
        assert binding.content_digest(seeded_form) == binding.content_digest(
            editor_form
        )

        # (a) digest-less (a database from before the fingerprints): the row
        # is claimed, its document is NOT rewritten (it is the seed's) and
        # only the digest is written — afterwards the row reads as seeded
        MapLayer.objects.filter(pk=huts.pk).update(style=editor_form, seed_digest="")
        with CaptureQueriesContext(connection) as queries:
            out = _seed()
        writes = _style_writes(queries.captured_queries)
        assert [verb for verb, _clause in writes] == ["UPDATE"] * len(writes), writes
        assert all(
            re.fullmatch(r'"seed_digest" = \'[0-9a-f]{16}\'', clause)
            for _verb, clause in writes
        ), writes
        huts = _row("huts")
        assert json.dumps(huts.style) == json.dumps(editor_form)
        assert huts.seed_state() == "seeded"
        assert "1 claimed (no digest recorded)" in out
        out = _seed()
        assert "0 customized, 0 detached, 0 reclaimed" in out
        assert "Seed complete: 0 created, 0 updated" in out

        # (b) with the current fingerprint: the curator saves the row in the
        # editor (the float form comes back as integers) — the next plain
        # run finds nothing customized and writes nothing
        MapLayer.objects.filter(pk=huts.pk).update(style=seeded_form)
        assert _row("huts").seed_state() == "seeded"  # one content, two forms
        MapLayer.objects.filter(pk=huts.pk).update(style=editor_form)  # the save
        assert _row("huts").seed_state() == "seeded"
        before = _snapshot()
        with CaptureQueriesContext(connection) as queries:
            out = _seed()
        assert _no_style_writes(queries.captured_queries) == []
        assert _snapshot() == before
        assert "0 customized, 0 detached, 0 reclaimed" in out

        # (c) a STALE fingerprint on the editor-saved row — one an earlier
        # build recorded over the float form: the row reads customized, a
        # plain run leaves it untouched, and --force-styles re-records the
        # digest WITHOUT rewriting the document (the content is the
        # seed's). Before B1 the re-recorded strict digest still
        # described the float form, so the row stayed customized forever
        # and every force run "wrote only the fingerprint" for nothing.
        MapLayer.objects.filter(pk=huts.pk).update(
            seed_digest=_strict_digest({"style": seeded_form, "bindings": None})
        )
        assert _row("huts").seed_state() == "customized"
        out = _seed()
        assert "customized — left untouched: huts [medium/full]" in out
        with CaptureQueriesContext(connection) as queries:
            out = _seed(force_styles=True)
        writes = _style_writes(queries.captured_queries)
        assert len(writes) == 1 and writes[0][0] == "UPDATE", writes
        assert re.fullmatch(r'"seed_digest" = \'[0-9a-f]{16}\'', writes[0][1]), writes
        huts = _row("huts")
        assert json.dumps(huts.style) == json.dumps(editor_form)  # not rewritten
        assert huts.seed_state() == "seeded"
        assert "reclaimed (--force-styles): huts [medium/full]" in out
        assert "0 customized, 0 detached, 1 reclaimed" in out
        before = _snapshot()
        with CaptureQueriesContext(connection) as queries:
            out = _seed()
        assert _no_style_writes(queries.captured_queries) == []
        assert _snapshot() == before
        assert "0 customized, 0 detached, 0 reclaimed" in out

    def test_an_editor_saved_template_stays_seeded_and_follows_the_seed(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Review round 3, B1 on a template row: ``poi-overlay [full]``
        carries 18 integral floats, which the editor re-saves as integers.
        Digest-less: not written (the content is the seed's), digest
        recorded, seeded. With the current fingerprint: a plain run writes
        nothing and reports nothing customized, and a changed seed
        definition reaches the template instead of being blocked as
        "customized — left untouched" forever."""
        _seed()
        template = _template("poi-overlay", FULL)
        seeded_form = template.document
        editor_form = _editor_form(seeded_form)
        assert json.dumps(editor_form) != json.dumps(seeded_form)
        assert binding.content_digest(seeded_form) == binding.content_digest(
            editor_form
        )
        MapStyleTemplate.objects.filter(pk=template.pk).update(
            document=editor_form, seed_digest=""
        )
        with CaptureQueriesContext(connection) as queries:
            out = _seed()
        writes = _style_writes(queries.captured_queries)
        assert len(writes) == 1 and writes[0][0] == "UPDATE", writes
        assert re.fullmatch(r'"seed_digest" = \'[0-9a-f]{16}\'', writes[0][1]), writes
        template = _template("poi-overlay", FULL)
        assert json.dumps(template.document) == json.dumps(editor_form)
        assert template.seed_state() == "seeded"
        out = _seed()
        assert "0 created, 0 updated, 3 unchanged" in out
        assert "0 customized, 0 detached, 0 reclaimed" in out

        # the seed definition changes in code: the template follows it
        _patch_template(monkeypatch, FULL, _retint)
        out = _seed()
        template = _template("poi-overlay", FULL)
        assert "#fcfcfc" in json.dumps(template.document)
        assert template.seed_state() == "seeded"
        assert "style template customized" not in out
        assert "0 created, 1 updated, 2 unchanged" in out
        assert "0 customized, 0 detached, 0 reclaimed" in out

    def test_a_seed_side_template_change_reaches_untouched_rows(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Review round 3, S4: the template identity is inside the
        fingerprint. A row untouched since the last seed FOLLOWS when the
        seed definition moves it to another template — it is re-bound
        (with the seed's bindings) and reads as seeded; the reverse — a
        curator re-binding a row — is ``test_a_row_rebound_to_another_
        template_is_reported``."""
        _seed()
        v2 = next(
            definition
            for definition in STYLE_TEMPLATES
            if (definition["slug"], definition["profile"])
            == (lib.POI_OVERLAY_TEMPLATE, FULL)
        )
        monkeypatch.setattr(
            map_seed,
            "STYLE_TEMPLATES",
            [
                *STYLE_TEMPLATES,
                {**v2, "slug": "poi-overlay-v2", "name": "POI overlays v2"},
            ],
        )
        monkeypatch.setitem(_entry("tourism"), "style_template", "poi-overlay-v2")
        out = _seed()
        tourism = _row("tourism")
        assert tourism.style_template_id == _template("poi-overlay-v2", FULL).pk
        assert tourism.style_bindings == lib.poi_bindings("tourism")
        assert tourism.seed_state() == "seeded"
        assert tourism.seed_digest == binding.content_digest(
            binding.row_seeded_content(tourism)
        )
        tourism = lib.POI_BINDINGS["tourism"]["cluster_max_zoom"]
        assert f"cluster_max_zoom={tourism}" in _tile_url(
            _served("tourism"), "wd-tourism"
        )
        # the other nine groups still bind the first template
        assert _template("poi-overlay", FULL).bound_layers.count() == 9
        assert "Style template created: poi-overlay-v2 [full]" in out
        assert "0 customized, 0 detached, 0 reclaimed" in out
        before = _snapshot()
        with CaptureQueriesContext(connection) as queries:
            out = _seed()
        assert _no_style_writes(queries.captured_queries) == []
        assert _snapshot() == before
        assert "0 customized, 0 detached, 0 reclaimed" in out

    def test_a_row_moving_to_another_template_is_gated_against_the_new_one(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Confirmation review: ONE run that rewrites template A AND moves
        a row from A to B. The gate fills ``covered`` per template, so
        with A checked first the moving row — still bound to A in the
        database — was validated against A's NEW schema with its STORED
        bindings and failed on a key only A gained (safe: nothing was
        written; wrong: nothing was the matter). Its plan now pre-covers
        it: it is checked against the template it binds AFTER the run. A
        curator row bound to A is still checked against A's new schema."""
        _seed()
        key = (lib.POI_OVERLAY_TEMPLATE, FULL)
        (definition,) = [
            item for item in STYLE_TEMPLATES if (item["slug"], item["profile"]) == key
        ]
        # B: today's template under a new slug — document AND schema,
        # copied before A changes
        monkeypatch.setattr(
            map_seed,
            "STYLE_TEMPLATES",
            [
                *STYLE_TEMPLATES,
                {
                    **definition,
                    "slug": "poi-overlay-v2",
                    "name": "POI overlays v2",
                    "document": deepcopy(definition["document"]),
                    "bindings_schema": deepcopy(definition["bindings_schema"]),
                },
            ],
        )

        def _with_tone(document: dict[str, Any]) -> dict[str, Any]:
            return {**document, "name": document["name"] + " — {{layer.tone}}"}

        # A: gains a required binding the document references
        _patch_template(monkeypatch, FULL, _with_tone)
        monkeypatch.setitem(
            lib.STYLE_TEMPLATE_SCHEMAS[key],
            "tone",
            {"type": "string", "description": "Tint of the style's name"},
        )
        # the nine rows that stay on A bind it …
        for group in GROUPS:
            if group != "tourism":
                monkeypatch.setitem(
                    _entry(group),
                    "style_bindings",
                    {**lib.poi_bindings(group), "tone": "warm"},
                )
        # … tourism moves to B with its bindings as they are
        monkeypatch.setitem(_entry("tourism"), "style_template", "poi-overlay-v2")
        # a curator row bound to A: the knob of the day linked, the new
        # key missing
        curator = MapLayer.objects.create(
            slug="curator-poi",
            spec="medium",
            profile=FULL,
            role=MapLayer.Role.overlay,
            style_template=_template(*key),
            style_bindings=lib.poi_bindings("restaurant"),
        )
        MapLayerParameter.objects.create(
            layer=curator,
            parameter=MapParameter.objects.get(slug=lib.POI_ICON_SCALE_PARAM),
        )

        # strict for the curator row: the run fails naming it — and only it
        with pytest.raises(CommandError) as excinfo:
            _seed()
        message = str(excinfo.value)
        assert (
            "curator-poi [medium/full] ← poi-overlay [full]: tone: required "
            "binding missing (no default)" in message
        )
        assert "tourism [medium/full]" not in message
        assert "{{layer.tone}}" not in json.dumps(_template(*key).document)
        assert _row("tourism").style_template_id == _template(*key).pk

        # the curator binds the key: the run goes through
        MapLayer.objects.filter(pk=curator.pk).update(
            style_bindings={**lib.poi_bindings("restaurant"), "tone": "warm"}
        )
        out = _seed()
        tourism = _row("tourism")
        assert tourism.style_template_id == _template("poi-overlay-v2", FULL).pk
        assert tourism.style_bindings == lib.poi_bindings("tourism")
        assert tourism.seed_state() == "seeded"
        assert _served("tourism")["name"] == "tourism"
        # the other nine follow the rewritten A, the curator row serves on
        assert _row("restaurant").style_template_id == _template(*key).pk
        assert _row("restaurant").style_bindings == {
            **lib.poi_bindings("restaurant"),
            "tone": "warm",
        }
        assert _served("restaurant")["name"] == "restaurant — warm"
        curator_row = MapLayer.objects.get(pk=curator.pk)
        assert curator_row.style_template_id == _template(*key).pk
        assert "Style template created: poi-overlay-v2 [full]" in out
        assert "Style template updated: poi-overlay [full]" in out
        assert "0 customized, 0 detached, 0 reclaimed" in out

    def test_materialized_rows_are_bound_again_by_one_plain_seed_run(self) -> None:
        """Review round 3, S3: ``map_templates_materialize`` writes the
        INLINE-form fingerprint for every row whose content still matched
        its digest, so a roll-forward (this image again) binds them all
        again in ONE plain run — nothing reads as detached. A row
        customized before the rollback keeps its stale fingerprint: it is
        reported detached, and only ``--force-styles`` re-attaches it."""
        _seed()
        MapLayer.objects.filter(slug="tourism", profile=FULL).update(
            style_bindings={**lib.poi_bindings("tourism"), "cluster_max_zoom": 8}
        )
        stale_digest = _row("tourism").seed_digest
        out = io.StringIO()
        call_command("map_templates_materialize", stdout=out)
        assert "30 of 30 template-bound row(s) materialized" in out.getvalue()
        assert "29 row(s) keep a matching seed fingerprint" in out.getvalue()
        assert "1 customized row(s) keep a stale fingerprint" in out.getvalue()
        assert not MapLayer.objects.filter(style_template__isnull=False).exists()
        for group in GROUPS:
            for profile in (FULL, SUBSET):
                row = _row(group, profile)
                if (group, profile) == ("tourism", FULL):
                    assert row.seed_state() == "customized"  # the pre-rollback edit
                    assert row.seed_digest == stale_digest
                else:
                    assert row.seed_state() == "seeded", (group, profile)
        for slug in POI_PRESENCE_SLUGS:
            row = MapLayer.objects.get(slug=slug)
            assert row.seed_state() == "seeded", slug

        out = _seed()
        for group in GROUPS:
            for profile in (FULL, SUBSET):
                row = _row(group, profile)
                if (group, profile) == ("tourism", FULL):
                    assert not row.is_bound  # customized before the rollback
                    assert "detached — left untouched: tourism [medium/full]" in out
                else:
                    assert row.is_bound and row.seed_state() == "seeded", (
                        group,
                        profile,
                    )
        for slug in POI_PRESENCE_SLUGS:
            assert MapLayer.objects.get(slug=slug).is_bound, slug
        assert "0 customized, 1 detached, 0 reclaimed" in out
        # the converting-run report: the 22 rows whose fingerprint followed
        # the materialized document are claimed and bound (no first run —
        # every row carries a digest)
        assert ", 29 claimed (no digest recorded)," in out
        assert "POI reference check" not in out
        out = _seed(force_styles=True)
        tourism = _row("tourism")
        assert tourism.is_bound and tourism.seed_state() == "seeded"
        assert tourism.style_bindings == lib.poi_bindings("tourism")
        assert "0 customized, 0 detached, 1 reclaimed" in out
        before = _snapshot()
        with CaptureQueriesContext(connection) as queries:
            out = _seed()
        assert _no_style_writes(queries.captured_queries) == []
        assert _snapshot() == before
        assert "0 customized, 0 detached, 0 reclaimed" in out

    def test_digest_less_materialized_rows_are_claimed_not_read_as_detached(
        self,
    ) -> None:
        """Confirmation review: ``map_templates_materialize`` reported every
        row whose fingerprint did not match as "customized … read as
        detached" — the rows that carried NO fingerprint among them, which
        the seed CLAIMS on the roll-forward like a first run (design D7).
        The report names the three outcomes separately now, each in the
        seed's words — and the seed does what it says."""
        _seed()
        # never seeded by this image (or seeded before the fingerprints)
        MapLayer.objects.filter(
            slug="restaurant", spec="medium", profile=SUBSET
        ).update(seed_digest="")
        # edited since the last seed: a stale fingerprint
        MapLayer.objects.filter(slug="tourism", profile=FULL).update(
            style_bindings={**lib.poi_bindings("tourism"), "cluster_max_zoom": 8}
        )
        out = io.StringIO()
        call_command("map_templates_materialize", stdout=out)
        report = out.getvalue()
        assert "30 of 30 template-bound row(s) materialized" in report
        assert (
            "28 row(s) keep a matching seed fingerprint — the next seed run binds "
            "them again." in report
        )
        assert (
            "1 digest-less row(s) keep no fingerprint — the next seed run claims "
            "them like a first run: binds them again (one that differs from the "
            "reference fixture is reported and left inline)." in report
        )
        assert (
            "1 customized row(s) keep a stale fingerprint — the next seed run "
            "leaves them untouched and reports them as detached (map_seed "
            "--force-styles re-attaches)." in report
        )
        assert "read as detached then" not in report
        assert _row("restaurant", SUBSET).seed_digest == ""  # nothing to record
        assert _row("tourism").seed_state() == "customized"

        # the roll-forward: claimed vs. detached, as announced
        out = _seed()
        restaurant = _row("restaurant", SUBSET)
        assert restaurant.is_bound and restaurant.seed_state() == "seeded"
        assert (
            "restaurant [medium/subset]" not in out
        )  # neither customized nor detached
        assert not _row("tourism").is_bound  # customized before the rollback
        assert "detached — left untouched: tourism [medium/full]" in out
        assert "0 customized, 1 detached, 0 reclaimed" in out
        # claimed: the digest-less row AND the 21 whose fingerprint followed
        # the inline document (the converting run, as in the sibling test)
        assert "29 claimed (no digest recorded)" in out
        # the materialized subset document IS the reference
        assert (
            "POI reference check: 0 of 1 digest-less row(s) differ from the "
            "reference fixture." in out
        )

    def test_the_write_phase_is_one_transaction(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Review round 3, S6: templates and layer rows are written in ONE
        transaction. A failure after the templates were written (here: on
        the second layer row) rolls them back too — never a rewritten
        template left behind with bound rows that were never validated
        against it. The two-phase gate still runs before it
        (``test_two_phase_gate_aborts_before_any_style_write``), and the
        digest-only writes' ``pgtrigger.ignore`` runs inside the block
        (``TestDigestOnlyWrites`` — every ``map_seed`` call there is
        inside it now)."""
        original = map_seed.Command._apply_layer
        written: list[int] = []

        def failing_after_one_row(
            command: map_seed.Command,
            plan: Any,
            params: dict[str, MapParameter],
            orgs: dict[str, Any],
        ) -> tuple[int, int]:
            result = original(command, plan, params, orgs)
            written.append(plan.existing.pk if plan.existing is not None else 0)
            if len(written) == 2:
                raise RuntimeError("boom between the rows")
            return result

        monkeypatch.setattr(map_seed.Command, "_apply_layer", failing_after_one_row)
        with pytest.raises(RuntimeError, match="boom between the rows"):
            _seed()
        assert len(written) == 2  # it got past the templates and a first row
        assert MapStyleTemplate.objects.count() == 0  # … which rolled back
        assert MapLayer.objects.count() == 0
        assert not MapLayerParameter.objects.filter(
            parameter__slug=lib.POI_ICON_SCALE_PARAM
        ).exists()

    def test_the_gate_rejects_fractional_zoom_bindings_and_uncastable_tile_params(
        self,
    ) -> None:
        """Review round 3, S5: the seed gate checks the ``integer`` zoom
        bindings and the values inside ``tile_extra_params`` — a bad seed
        definition fails naming the row and the key, before any write."""
        _seed()
        entry = _entry("utilities")
        seed_bindings = entry["style_bindings"]
        before = _snapshot()
        try:
            entry["style_bindings"] = {**seed_bindings, "cluster_max_zoom": 9.5}
            with pytest.raises(
                CommandError,
                match=r"utilities \[medium/full\] ← poi-overlay \[full\]: "
                "cluster_max_zoom: expected an integer, got float",
            ):
                _seed()
            assert _snapshot() == before
            entry["style_bindings"] = {
                **seed_bindings,
                "tile_extra_params": "&importance_threshold=65.5",
            }
            with pytest.raises(
                CommandError,
                match=r"utilities \[medium/full\] ← poi-overlay \[full\]: "
                "tile_extra_params importance_threshold='65.5' is not an integer",
            ):
                _seed()
            assert _snapshot() == before
            # confirmation review: a value the cast overflows on (PostgreSQL
            # int4), and a zoom the grid formula overflows on
            for value, problem in (
                (
                    "&importance_threshold=99999999999",
                    (
                        "importance_threshold='99999999999' is outside the "
                        "PostgreSQL integer range"
                    ),
                ),
                (
                    "&cluster_ref_zoom=2000000000",
                    "cluster_ref_zoom='2000000000' is outside the zoom range 0–24",
                ),
            ):
                entry["style_bindings"] = {
                    **seed_bindings,
                    "tile_extra_params": value,
                }
                with pytest.raises(
                    CommandError,
                    match=r"utilities \[medium/full\] ← poi-overlay \[full\]: "
                    "tile_extra_params " + re.escape(problem),
                ):
                    _seed()
                assert _snapshot() == before
        finally:
            entry["style_bindings"] = seed_bindings


def _bake_multiplier(expression: Any) -> Any:
    """``["*", v, "{{poi.icon_scale}}", …]`` stops → literal values (the
    multiplier resolved to 1)."""
    if isinstance(expression, list) and expression[:1] == ["interpolate"]:
        return [
            "interpolate",
            ["linear"],
            ["zoom"],
            *[
                _bake_multiplier(item)
                for pair in zip(expression[3::2], expression[4::2], strict=True)
                for item in pair
            ],
        ]
    if isinstance(expression, list) and expression[:1] == ["*"]:
        return [
            "*",
            expression[1],
            *[
                1 if item == lib.POI_ICON_SCALE_TOKEN else item
                for item in expression[2:]
            ],
        ]
    return expression


def _gain_key(document: dict[str, Any]) -> dict[str, Any]:
    """The admin's edit of the stored full template: a new binding on the
    raw layer, the icon-scale knob baked in."""
    raw = next(
        layer for layer in document["layers"] if layer["id"] == "wd-{{layer.slug}}"
    )
    raw["layout"]["text-offset"] = "{{layer.extra}}"
    for layer in document["layers"]:
        if "icon-size" in layer["layout"]:
            layer["layout"]["icon-size"] = _bake_multiplier(
                layer["layout"]["icon-size"]
            )
    return document


def _add_fill_layer(document: dict[str, Any]) -> dict[str, Any]:
    """A full-profile-only layer type — outside the subset whitelist."""
    return {
        **deepcopy(document),
        "layers": [
            *document["layers"],
            {
                "id": "fill-{{layer.slug}}",
                "type": "fill",
                "source": next(iter(document["sources"])),
            },
        ],
    }


def _without_tile_url(document: dict[str, Any]) -> dict[str, Any]:
    stripped = deepcopy(document)
    for source in stripped["sources"].values():
        source["tiles"] = ["<tiles>"]
    return stripped


def _retint(document: dict[str, Any]) -> dict[str, Any]:
    """A code-side document change: every pure white becomes off-white."""
    return json.loads(json.dumps(document).replace("#ffffff", "#fcfcfc"))
