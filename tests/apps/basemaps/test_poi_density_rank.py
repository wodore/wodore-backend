"""The within-kind density rank's style side (openspec ``poi-density-rank``,
PR A — the mechanism, disabled in the seed).

* the two new bindings (``tile_extra_fields``, ``sort_key``) and the one
  non-cluster ``tile_extra_params`` name (``isolation_floor``): their
  validation matrices;
* the seed gate rule tying a filter / sort key that reads ``isolation_m``
  to the field and the floor — in ``seed_lib``, in ``MapLayer.clean()``
  and in ``map_seed`` (naming the row and the missing piece);
* the density clause's grammar through the ``_matches`` evaluator of
  ``test_poi_visibility.py`` (the spec's scenarios), the frontend readers
  (all-raw zoom, twin mirror), "never drops when zooming in";
* the sort key (isolated first within a kind, importance first across
  kinds, the default keeps parity — the parity test itself is
  ``test_map_seed_templates``);
* the committed density-gated sample (both CI validators read it);
* the subset template untouched; a flip rotates only its row; presence
  and overlay share one tile URL.

Database tests are grouped: every ``map_seed`` run costs ~30 s.
"""

from __future__ import annotations

import json
from copy import deepcopy
from typing import Any

import pytest

from tests.apps.basemaps.test_map_seed_templates import (
    FIXTURES,
    FULL,
    GROUPS,
    SUBSET,
    _bound,
    _bound_presence,
    _seed,
    _values,
)
from tests.apps.basemaps.test_poi_visibility import _matches

from django.core.management.base import CommandError
from django.utils import timezone

from server.apps.basemaps import binding
from server.apps.basemaps import seed_lib as lib
from server.apps.basemaps.models import MapLayer, MapStyleTemplate

SAMPLE = FIXTURES / "styles" / "poi-overlay-density-sample--medium--full.json"
DENSITY = lib.density_gate(lib.POI_DENSITY_SAMPLE_LADDER)
FLOOR48 = f"&importance_threshold={lib.AMENITY_OVERLAYS['restaurant'].graduation}&isolation_floor=48"
ISO_VALUE = dict(isolation_m=2800)  # a village restaurant


def _sample_values(band: str = "raw_filter", **overrides: Any) -> dict[str, Any]:
    """The flip's binding values — ``raw_filter`` on an overlay row, the
    primary band's ``primary_filter`` on a presence row."""
    return {
        band: lib.POI_DENSITY_SAMPLE_FILTER,
        "tile_extra_params": FLOOR48,
        "tile_extra_fields": ",isolation_m",
        "sort_key": lib.POI_RANK_SORT_KEY,
        **overrides,
    }


class TestTileExtraFieldsBinding:
    """``tile_extra_fields``: empty or comma-prefixed allowlisted tokens,
    each once, none the template carries — parsed, not substring-matched."""

    TEMPLATE_FIELDS = lib.template_fields(lib.POI_TILE_URL_TEMPLATE)

    @pytest.mark.parametrize(
        ("value", "problem"),
        [
            ("", None),
            (",isolation_m", None),
            (",isolation_m,isolation_m", "set more than once"),
            (",elevation", "already carried by the template's fields list"),
            (",importance", "already carried"),
            (",density_rank", "not an opt-in tile property (allowed: isolation_m)"),
            (",isolation", "not an opt-in tile property"),
            ("isolation_m", "must start with ','"),
            (", isolation_m", "not a bare field name"),
            (",isolation_m,", "not a bare field name"),
            (None, "must be a string"),
            (3, "must be a string"),
        ],
    )
    def test_matrix(self, value: Any, problem: str | None) -> None:
        found = lib.tile_extra_fields_problem(value, self.TEMPLATE_FIELDS)
        assert (found is None) == (problem is None), found
        if problem is not None:
            assert problem in (found or "")

    def test_the_template_fields_are_parsed_without_the_token(self) -> None:
        assert "{{" not in self.TEMPLATE_FIELDS
        assert self.TEMPLATE_FIELDS.endswith(",elevation")
        assert "isolation_m" not in self.TEMPLATE_FIELDS

    def test_the_schema_declares_it_with_an_empty_default(self) -> None:
        for key in (
            (lib.POI_OVERLAY_TEMPLATE, FULL),
            (lib.POI_OVERLAY_TEMPLATE, SUBSET),
            (lib.POI_PRESENCE_TEMPLATE, FULL),
        ):
            entry = lib.STYLE_TEMPLATE_SCHEMAS[key]["tile_extra_fields"]
            assert entry["type"] == "string" and entry["default"] == ""
            assert "isolation_m" in entry["description"]
        # the sort key: full overlay and presence only
        for key in (
            (lib.POI_OVERLAY_TEMPLATE, FULL),
            (lib.POI_PRESENCE_TEMPLATE, FULL),
        ):
            assert (
                lib.STYLE_TEMPLATE_SCHEMAS[key]["sort_key"]["default"]
                == lib._poi_sort_key()
            )
        assert (
            "sort_key"
            not in lib.STYLE_TEMPLATE_SCHEMAS[(lib.POI_OVERLAY_TEMPLATE, SUBSET)]
        )


class TestIsolationFloorParam:
    @pytest.mark.parametrize(
        ("value", "problem"),
        [
            ("", None),
            ("&importance_threshold=60", None),
            ("&importance_threshold=60&isolation_floor=48", None),
            ("&isolation_floor=0", None),
            ("&isolation_floor=100", None),
            ("&isolation_floor=101", "outside 0–100"),
            ("&isolation_floor=-1", "outside 0–100"),
            ("&isolation_floor=4.5", "not an integer"),
            ("&isolation_floor=48&isolation_floor=50", "set more than once"),
            ("&isolation_floor=", "not a &name=value parameter"),
            ("&isolation_floor", "not a &name=value parameter"),
            ("&isolation_floor=abc", "not an integer"),
            ("&isolation_floor=048", None),  # a leading zero is still an integer
            ("&min_isolation=60", "not a cluster parameter"),
        ],
    )
    def test_matrix(self, value: str, problem: str | None) -> None:
        found = lib.tile_extra_params_problem(value)
        assert (found is None) == (problem is None), found
        if problem is not None:
            assert problem in (found or ""), found

    def test_the_forwarded_set_is_unchanged(self) -> None:
        assert lib.FORWARDABLE_CLUSTER_PARAMS == {
            "importance_threshold",
            "cluster_max_zoom",
            "cluster_radius_m",
            "cluster_ref_zoom",
        }
        assert lib.POI_ISOLATION_FLOOR_PARAM == "isolation_floor"
        assert lib.POI_ISOLATION_FLOOR_PARAM not in lib.FORWARDABLE_CLUSTER_PARAMS


class TestDensityGate:
    def test_the_clause_shape(self) -> None:
        assert DENSITY == [
            ">=",
            ["coalesce", ["get", "isolation_m"], 3000],
            ["step", ["zoom"], 1600, 13, 1000, 14, 600, 15, 300, 16, 0],
        ]

    @pytest.mark.parametrize(
        ("isolation", "zoom", "admitted"),
        [
            # a village restaurant (2,800 m) is in from the layer's floor
            (2800, 12, True),
            (2800, 14.3, True),
            (2800, 16, True),
            # the fringe (800 m): below 1,000 until z14, below 600 from z14
            (800, 12, False),
            (800, 13, False),
            (800, 14, True),
            (800, 13.99, False),
            # the old town (265 m): below 300 until z16, everything from z16
            (265, 14, False),
            (265, 15, False),
            (265, 16, True),
            (300, 15, True),  # the threshold is inclusive
            # a missing property reads isolated (a tile that lost the stage,
            # a non-opting tile): in everywhere
            (None, 12, True),
            (None, 15.5, True),
        ],
    )
    def test_grammar(self, isolation: int | None, zoom: float, admitted: bool) -> None:
        props: dict[str, Any] = {"count": 1, "importance": 48}
        if isolation is not None:
            props["isolation_m"] = isolation
        assert _matches(lib.POI_DENSITY_SAMPLE_FILTER, zoom, **props) is admitted, (
            isolation,
            zoom,
        )

    def test_a_cluster_feature_is_never_admitted(self) -> None:
        assert not _matches(lib.POI_DENSITY_SAMPLE_FILTER, 16, count=3, importance=60)
        assert not _matches(
            lib.POI_DENSITY_SAMPLE_FILTER, 16, count=3, isolation_m=3000
        )

    def test_below_the_importance_floor_nothing_is_admitted(self) -> None:
        assert not _matches(lib.POI_DENSITY_SAMPLE_FILTER, 16, count=1, importance=47)
        assert _matches(lib.POI_DENSITY_SAMPLE_FILTER, 16, count=1, importance=48)

    def test_ungated_forms_carry_no_density_clause(self) -> None:
        assert lib.ungated_filter(lib.POI_DENSITY_SAMPLE_FILTER) == [
            "all",
            ["==", ["get", "count"], 1],
            [">=", ["get", "importance"], 48],
        ]
        assert (
            lib.ungated_filter(lib.density_gate(((12, 2000), (13, 1000), (14, 0))))
            is True
        )

    @pytest.mark.parametrize(
        "stops",
        [
            ((13, 1000), (14, 600), (15, 300), (16, 0)),
            ((11, 2000), (12, 1500), (13, 0)),
        ],
    )
    def test_never_drops_when_zooming_in(
        self, stops: tuple[tuple[int, int], ...]
    ) -> None:
        clause = lib.density_gate(stops)
        problems = lib.density_gate_problems(clause, all_raw_zoom=stops[-1][0])
        assert problems == []
        zooms = [z / 2 for z in range(40)]
        for isolation in (
            0,
            100,
            299,
            300,
            599,
            600,
            999,
            1000,
            1500,
            1999,
            2000,
            2999,
            3000,
        ):
            admitted = [_matches(clause, z, isolation_m=isolation) for z in zooms]
            assert admitted == sorted(admitted), (stops, isolation)  # monotone

    def test_gate_problems(self) -> None:
        assert lib.density_gate_problems(
            [">=", ["get", "isolation_m"], 1]
        )  # not coalesced
        bad = lib.density_gate(((12, 1000), (13, 2000), (14, 0)))  # increasing
        assert any("non-increasing" in p for p in lib.density_gate_problems(bad))
        nonzero = lib.density_gate(((12, 1000), (13, 500)))  # last output not 0
        assert any("must be 0" in p for p in lib.density_gate_problems(nonzero))
        assert lib.density_gate_problems(DENSITY, all_raw_zoom=16) == []
        assert any(
            "all-raw zoom is z15" in p
            for p in lib.density_gate_problems(DENSITY, all_raw_zoom=15)
        )

    def test_the_proposed_ladders_end_at_their_all_raw_zoom(self) -> None:
        assert set(lib.POI_DENSITY_LADDERS) == set(GROUPS) == set(lib.POI_KIND_FLOORS)
        for family, (overlay, presence) in lib.POI_DENSITY_LADDERS.items():
            spec = lib.AMENITY_OVERLAYS[family]
            assert overlay[-1] == (spec.gate[-1][0], 0), family
            assert lib.density_gate_problems(lib.density_gate(overlay)) == []
            assert lib.density_gate_problems(lib.density_gate(presence)) == []
            assert presence[-1][0] >= overlay[-1][0]
        assert lib.POI_DENSITY_LADDERS["restaurant"] == (
            ((12, 2000), (13, 1000), (14, 600), (15, 300), (16, 0)),
            ((13, 2000), (14, 1000), (15, 600), (16, 300), (17, 0)),
        )
        assert lib.POI_ISOLATION_FLOORS == lib.POI_KIND_FLOORS


class TestFrontendReaders:
    """Ports of the frontend's two readers of the raw filter
    (``src/selection/cluster-behavior.ts`` ``importanceGateAllRawZoom``,
    ``src/components/map/selection-twins.ts`` ``twinMirrorFilter``)."""

    @staticmethod
    def _all_raw_zoom(filt: Any) -> int:
        """Every ``step`` on ``zoom`` anywhere in the filter: the MAXIMUM
        last-stop zoom (capped at 17 by the frontend)."""
        found: list[int] = []

        def walk(node: Any) -> None:
            if isinstance(node, list):
                if len(node) >= 3 and node[0] == "step" and node[1] == ["zoom"]:
                    found.append(int(node[-2]))
                for child in node:
                    walk(child)

        walk(filt)
        return min(17, max(found))

    @staticmethod
    def _twin_mirror(filt: Any) -> Any:
        """Drop every top-level ``all`` clause that reads ``zoom``."""
        assert filt[0] == "all"
        kept = [c for c in filt[1:] if "zoom" not in json.dumps(c)]
        return ["all", *kept]

    def test_all_raw_zoom_is_the_importance_ladder_s(self) -> None:
        spec = lib.AMENITY_OVERLAYS["restaurant"]
        importance = lib.importance_gate(spec.gate)
        assert importance[2][-2] == 16
        with_density = ["all", ["==", ["get", "count"], 1], importance, DENSITY]
        assert DENSITY[2][-2] == 16
        assert self._all_raw_zoom(with_density) == self._all_raw_zoom(
            ["all", ["==", ["get", "count"], 1], importance]
        )
        assert self._all_raw_zoom(lib.POI_DENSITY_SAMPLE_FILTER) == 16

    def test_twin_mirror_drops_the_clause(self) -> None:
        assert self._twin_mirror(lib.POI_DENSITY_SAMPLE_FILTER) == [
            "all",
            ["==", ["get", "count"], 1],
            [">=", ["get", "importance"], 48],
        ]
        assert self._twin_mirror(lib.POI_DENSITY_SAMPLE_FILTER) == lib.ungated_filter(
            lib.POI_DENSITY_SAMPLE_FILTER
        )


def _sort_key_value(key: list[Any], **props: Any) -> float:
    """Evaluate the sort-key expression for one feature (the operators the
    two keys use)."""

    def run(node: Any) -> Any:
        if not isinstance(node, list):
            return node
        op, *args = node
        if op == "get":
            return props.get(args[0])
        if op == "coalesce":
            return next((v for a in args if (v := run(a)) is not None), None)
        if op == "length":
            return len(run(args[0]))
        if op == "case":
            *pairs, fallback = args
            for cond, value in zip(pairs[::2], pairs[1::2], strict=True):
                if run(cond):
                    return run(value)
            return run(fallback)
        vals = [run(a) for a in args]
        if op == "-":
            return -vals[0] if len(vals) == 1 else vals[0] - vals[1]
        if op == "+":
            return sum(vals)
        if op == "*":
            out = 1
            for v in vals:
                out *= v
            return out
        if op == ">=":
            return vals[0] >= vals[1]
        if op == ">":
            return vals[0] > vals[1]
        raise AssertionError(op)

    return float(run(key))


class TestSortKey:
    def test_isolated_first_within_a_kind(self) -> None:
        # equal importance and name state: the isolated place has the LOWER
        # (placed first) key
        village = _sort_key_value(
            lib.POI_RANK_SORT_KEY, importance=48, isolation_m=2800, name="x"
        )
        old_town = _sort_key_value(
            lib.POI_RANK_SORT_KEY, importance=48, isolation_m=265, name="x"
        )
        assert village < old_town
        # 2,800 m -> rank 1 (term 8); 265 m -> rank 4 (term 2)
        assert village == -(48 * 10 + 8 + 5) and old_town == -(48 * 10 + 2 + 5)

    def test_importance_first_across_kinds(self) -> None:
        hospital = _sort_key_value(
            lib.POI_RANK_SORT_KEY, importance=75, isolation_m=100, name=""
        )
        village_restaurant = _sort_key_value(
            lib.POI_RANK_SORT_KEY, importance=48, isolation_m=3000, name="R"
        )
        assert hospital < village_restaurant

    def test_rank_stops(self) -> None:
        for iso, rank in (
            (3000, 1),
            (2000, 1),
            (1999, 2),
            (1000, 2),
            (999, 3),
            (500, 3),
            (499, 4),
            (250, 4),
            (249, 5),
            (0, 5),
        ):
            value = _sort_key_value(
                lib.POI_RANK_SORT_KEY, importance=48, isolation_m=iso, name=""
            )
            assert value == -(480 + 2 * (5 - rank)), (iso, rank)
        # a missing property reads isolated (coalesced)
        assert _sort_key_value(lib.POI_RANK_SORT_KEY, importance=48, name="") == -(
            480 + 8
        )

    def test_the_default_is_todays_key_and_reads_no_zoom(self) -> None:
        assert (
            lib.STYLE_TEMPLATE_SCHEMAS[(lib.POI_OVERLAY_TEMPLATE, FULL)]["sort_key"][
                "default"
            ]
            == lib._poi_sort_key()
        )
        assert "zoom" not in json.dumps(lib.POI_RANK_SORT_KEY)
        assert "isolation_m" not in json.dumps(lib._poi_sort_key())


class TestSeedGate:
    """``density_problems``: a reader of ``isolation_m`` needs the field in
    ``tile_extra_fields`` AND the floor in ``tile_extra_params``."""

    READER = {"raw_filter": lib.POI_DENSITY_SAMPLE_FILTER}

    def test_a_filter_without_the_field_is_rejected(self) -> None:
        problems = lib.density_problems({**self.READER, "tile_extra_params": FLOOR48})
        assert (
            len(problems) == 1
            and "raw_filter" in problems[0]
            and "tile_extra_fields" in problems[0]
        )

    def test_a_filter_without_the_floor_is_rejected(self) -> None:
        problems = lib.density_problems(
            {
                **self.READER,
                "tile_extra_fields": ",isolation_m",
                "tile_extra_params": "&importance_threshold=60",
            }
        )
        assert len(problems) == 1 and "isolation_floor" in problems[0]

    def test_both_present_is_accepted(self) -> None:
        assert (
            lib.density_problems(
                {
                    **self.READER,
                    "tile_extra_fields": ",isolation_m",
                    "tile_extra_params": FLOOR48,
                }
            )
            == []
        )

    def test_a_sort_key_without_the_field_is_rejected(self) -> None:
        problems = lib.density_problems(
            {
                "sort_key": lib.POI_RANK_SORT_KEY,
                "tile_extra_params": FLOOR48,
                "tile_extra_fields": "",
            }
        )
        assert (
            len(problems) == 1
            and "sort_key" in problems[0]
            and "tile_extra_fields" in problems[0]
        )

    def test_the_field_or_the_floor_without_a_reader_is_accepted(self) -> None:
        assert (
            lib.density_problems(
                {"tile_extra_fields": ",isolation_m", "tile_extra_params": FLOOR48}
            )
            == []
        )
        assert lib.density_problems({"tile_extra_fields": ",isolation_m"}) == []
        assert lib.density_problems({"tile_extra_params": FLOOR48}) == []

    def test_a_plate_filter_may_not_read_it(self) -> None:
        values = {
            "raw_filter": lib.POI_DENSITY_SAMPLE_FILTER,
            "raw_plate_filter": lib.POI_DENSITY_SAMPLE_FILTER,
            "tile_extra_fields": ",isolation_m",
            "tile_extra_params": FLOOR48,
        }
        problems = lib.density_problems(values)
        assert (
            len(problems) == 1
            and "raw_plate_filter" in problems[0]
            and "UNGATED" in problems[0]
        )

    def test_the_binding_problem_helper(self) -> None:
        document = lib.STYLE_TEMPLATES[(lib.POI_OVERLAY_TEMPLATE, FULL)]
        values = {**_sample_values(), "tile_extra_fields": ",density_rank"}
        problems = lib.tile_extra_fields_binding_problems(document, values)
        assert any("tile_extra_fields" in p and "not an opt-in" in p for p in problems)
        assert lib.tile_extra_fields_binding_problems(document, _sample_values()) == []
        assert lib.template_tile_fields(document) == lib.template_fields(
            lib.POI_TILE_URL_TEMPLATE
        )

    def test_the_seeded_rows_bind_nothing_new(self) -> None:
        for group in GROUPS:
            for profile in (FULL, SUBSET):
                values = _values(group, profile)
                assert values["tile_extra_fields"] == "", (group, profile)
                assert "isolation_m" not in json.dumps(values)
                assert "isolation_floor" not in values["tile_extra_params"]
                if profile == FULL:
                    assert values["sort_key"] == lib._poi_sort_key()
        for family in lib.POI_PRESENCE_FAMILIES:
            values = lib.poi_presence_bindings(family)
            assert (
                values["tile_extra_fields"] == ""
                and values["sort_key"] == lib._poi_sort_key()
            )
            assert "isolation_m" not in json.dumps(values)


class TestDensitySample:
    """The committed sample: the restaurant overlay bound with the density
    gate — what both CI validators check (``map-style-spec`` reads
    ``fixtures/styles`` as a directory)."""

    def test_equals_the_documented_example(self) -> None:
        sample = json.loads(SAMPLE.read_text())
        regenerated = _bound("restaurant", **_sample_values())
        assert binding.canonical_json(sample) == binding.canonical_json(regenerated)
        text = json.dumps(sample)
        assert "{{layer." not in text and "{{poi." not in text

    def test_differs_from_the_plain_document_in_four_places(self) -> None:
        sample = json.loads(SAMPLE.read_text())
        plain = _bound("restaurant")

        def by_id(document: dict[str, Any]) -> dict[str, dict[str, Any]]:
            return {layer["id"]: layer for layer in document["layers"]}

        gated_doc = deepcopy(sample)
        gated = by_id(gated_doc)
        plain_by_id = by_id(plain)
        assert gated["wd-restaurant"]["filter"] == lib.POI_DENSITY_SAMPLE_FILTER
        # the hover plate's raw branch IS the raw layer's filter (inside the
        # raw floor): the density clause rides it (a tap target exists
        # exactly where the icon draws)
        assert (
            gated["wd-restaurant-hover"]["filter"][2][2]
            == lib.POI_DENSITY_SAMPLE_FILTER
        )
        assert gated["wd-restaurant-hover"]["filter"][2][0] == "all"
        assert gated["wd-restaurant-hover"]["filter"][2][1] == [">=", ["zoom"], 12]
        assert (
            gated["wd-restaurant"]["layout"]["symbol-sort-key"] == lib.POI_RANK_SORT_KEY
        )
        assert "isolation_m" in gated_doc["sources"]["wd-restaurant"]["tiles"][0]
        assert "isolation_floor=48" in gated_doc["sources"]["wd-restaurant"]["tiles"][0]
        # restore the four: the documents are equal again
        gated_doc["sources"]["wd-restaurant"]["tiles"][0] = plain["sources"][
            "wd-restaurant"
        ]["tiles"][0]
        gated["wd-restaurant"]["filter"] = plain_by_id["wd-restaurant"]["filter"]
        gated["wd-restaurant-hover"]["filter"] = plain_by_id["wd-restaurant-hover"][
            "filter"
        ]
        gated["wd-restaurant"]["layout"]["symbol-sort-key"] = plain_by_id[
            "wd-restaurant"
        ]["layout"]["symbol-sort-key"]
        assert gated_doc == plain

    def test_ungated_and_twin_filters_carry_no_density_clause(self) -> None:
        sample = json.loads(SAMPLE.read_text())
        by_id = {layer["id"]: layer for layer in sample["layers"]}
        assert "isolation_m" not in json.dumps(
            by_id["wd-restaurant-selected"]["filter"]
        )
        assert "isolation_m" not in json.dumps(
            by_id["wd-restaurant-selected-icon"]["filter"]
        )
        assert "isolation_m" not in json.dumps(by_id["wd-restaurant-clusters"])
        # the hover plate DOES carry it (its raw branch is the icon layer's filter)
        assert "isolation_m" in json.dumps(by_id["wd-restaurant-hover"]["filter"])

    def test_every_zoom_clause_ends_at_16(self) -> None:
        sample = json.loads(SAMPLE.read_text())
        raw = {layer["id"]: layer for layer in sample["layers"]}["wd-restaurant"]

        def last_stops(node: Any) -> list[int]:
            found: list[int] = []
            if isinstance(node, list):
                if len(node) >= 3 and node[0] == "step" and node[1] == ["zoom"]:
                    found.append(int(node[-2]))
                for child in node:
                    found.extend(last_stops(child))
            return found

        assert last_stops(raw["filter"]) == [16]
        assert lib.density_gate_problems(DENSITY, all_raw_zoom=16) == []
        assert (
            raw["minzoom"] == 12
        )  # the layer's own floor: the step's base output (1,600 m) applies from here


class TestSubsetUntouched:
    def test_the_subset_template_reads_nothing_new(self) -> None:
        document = lib.STYLE_TEMPLATES[(lib.POI_OVERLAY_TEMPLATE, SUBSET)]
        assert "isolation_m" not in json.dumps(document)
        assert "symbol-sort-key" not in json.dumps(document)
        raw = next(
            layer for layer in document["layers"] if layer["id"] == "wd-{{layer.slug}}"
        )
        assert raw["filter"] == lib.POI_RAW_COUNT_FILTER
        bound = _bound("restaurant", SUBSET)
        assert "isolation_m" not in json.dumps(bound)

    def test_the_templates_carry_the_tokens(self) -> None:
        full = json.dumps(lib.STYLE_TEMPLATES[(lib.POI_OVERLAY_TEMPLATE, FULL)])
        assert full.count("{{layer.sort_key}}") == 1
        assert full.count("{{layer.tile_extra_fields}}") == 1
        presence = json.dumps(lib.STYLE_TEMPLATES[(lib.POI_PRESENCE_TEMPLATE, FULL)])
        assert presence.count("{{layer.sort_key}}") == 2  # both bands' icon layers
        assert presence.count("{{layer.tile_extra_fields}}") == 1
        subset = json.dumps(lib.STYLE_TEMPLATES[(lib.POI_OVERLAY_TEMPLATE, SUBSET)])
        assert subset.count("{{layer.sort_key}}") == 0
        assert subset.count("{{layer.tile_extra_fields}}") == 1


@pytest.mark.django_db
class TestSeededFlip:
    """On a seeded catalog: the flip is row data — a binding change rotates
    only that row's ``style_version`` and body; presence and overlay stay on
    one tile URL once both are bound the same way; the seed gate rejects a
    half flip naming the row. One ``map_seed`` run per test (≈30 s)."""

    @pytest.fixture(autouse=True)
    def _seeded(self) -> None:
        if not MapLayer.objects.filter(slug="restaurant").exists():
            _seed()

    def test_a_flip_rotates_only_its_row_and_the_url_equality_holds(
        self,
    ) -> None:
        from server.apps.basemaps.api import style_version

        def version(slug: str) -> str | None:
            return style_version(
                MapLayer.objects.get(slug=slug, spec="medium", profile=FULL)
            )

        overlay = MapLayer.objects.get(slug="restaurant", spec="medium", profile=FULL)
        presence = MapLayer.objects.get(
            slug="restaurant-presence", spec="medium", profile=FULL
        )
        before = {
            slug: version(slug)
            for slug in ("restaurant", "tourism", "restaurant-presence")
        }
        assert all(before.values()), before
        values = {**(overlay.style_bindings or {}), **_sample_values()}
        MapLayer.objects.filter(pk=overlay.pk).update(
            style_bindings=values, modified=timezone.now()
        )
        after = {
            slug: version(slug)
            for slug in ("restaurant", "tourism", "restaurant-presence")
        }
        assert after["restaurant"] != before["restaurant"]
        assert after["tourism"] == before["tourism"]
        assert after["restaurant-presence"] == before["restaurant-presence"]
        overlay.refresh_from_db()
        served = overlay.effective_style()
        assert served is not None and "isolation_m" in json.dumps(served)
        # the presence still requests the same tiles as the overlay once it
        # is bound the same way (one tile URL, one tile cache)
        presence_values = {
            **(presence.style_bindings or {}),
            **_sample_values("primary_filter"),
        }
        MapLayer.objects.filter(pk=presence.pk).update(
            style_bindings=presence_values, modified=timezone.now()
        )
        presence.refresh_from_db()
        presence.clean()
        block = presence.effective_style()
        assert block is not None
        assert (
            block["sources"]["wd-basemap-restaurant"]["tiles"]
            == served["sources"]["wd-restaurant"]["tiles"]
        )

    @staticmethod
    def _flipped(**overrides: Any) -> list[dict[str, Any]]:
        """``map_seed.LAYERS`` with the restaurant overlay and presence
        rows bound to the density values (the seed definitions are built
        at import — patch the list the command reads)."""
        from server.apps.basemaps.management.commands import map_seed

        layers = deepcopy(map_seed.LAYERS)
        hit = 0
        for definition in layers:
            if definition["slug"] == "restaurant":
                definition["style_bindings"] = {
                    **definition["style_bindings"],
                    **_sample_values(),
                    **overrides,
                }
                hit += 1
            elif definition["slug"] == "restaurant-presence":
                definition["style_bindings"] = {
                    **definition["style_bindings"],
                    **_sample_values("primary_filter"),
                    **overrides,
                }
                hit += 1
        assert hit == 2, hit
        return layers

    def test_the_seed_gate_rejects_a_half_flip(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from server.apps.basemaps.management.commands import map_seed

        monkeypatch.setattr(
            map_seed,
            "LAYERS",
            self._flipped(tile_extra_fields="", sort_key=lib._poi_sort_key()),
        )
        with pytest.raises(CommandError) as excinfo:
            _seed()
        message = str(excinfo.value)
        assert "restaurant" in message and "tile_extra_fields" in message, message

    def test_the_seed_accepts_a_full_flip(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from server.apps.basemaps.management.commands import map_seed

        monkeypatch.setattr(map_seed, "LAYERS", self._flipped())
        _seed()
        overlay = MapLayer.objects.get(slug="restaurant", spec="medium", profile=FULL)
        served = overlay.effective_style()
        assert served is not None
        assert "isolation_m" in served["sources"]["wd-restaurant"]["tiles"][0]
        assert "isolation_floor=48" in served["sources"]["wd-restaurant"]["tiles"][0]
        presence = MapLayer.objects.get(
            slug="restaurant-presence", spec="medium", profile=FULL
        ).effective_style()
        assert presence is not None
        assert (
            presence["sources"]["wd-basemap-restaurant"]["tiles"]
            == served["sources"]["wd-restaurant"]["tiles"]
        )


@pytest.mark.django_db
class TestMapLayerClean:
    """The admin path: ``MapLayer.clean()`` rejects the half flips naming
    the binding and the missing piece, and accepts the full one."""

    @pytest.fixture(autouse=True)
    def _seeded(self) -> None:
        if not MapLayer.objects.filter(slug="restaurant").exists():
            _seed()

    @pytest.mark.parametrize(
        ("overrides", "needle"),
        [
            ({"raw_filter": lib.POI_DENSITY_SAMPLE_FILTER}, "tile_extra_fields"),
            (
                {
                    "raw_filter": lib.POI_DENSITY_SAMPLE_FILTER,
                    "tile_extra_fields": ",isolation_m",
                },
                "isolation_floor",
            ),
            ({"sort_key": lib.POI_RANK_SORT_KEY}, "tile_extra_fields"),
            ({"tile_extra_fields": ",density_rank"}, "not an opt-in"),
            (
                {"tile_extra_params": "&importance_threshold=60&isolation_floor=101"},
                "outside 0–100",
            ),
        ],
    )
    def test_rejected(self, overrides: dict[str, Any], needle: str) -> None:
        from django.core.exceptions import ValidationError

        row = MapLayer.objects.get(slug="restaurant", spec="medium", profile=FULL)
        row.style_bindings = {**(row.style_bindings or {}), **overrides}
        with pytest.raises(ValidationError) as excinfo:
            row.clean()
        messages = json.dumps(excinfo.value.message_dict, ensure_ascii=False)
        assert needle in messages, messages

    def test_accepted(self) -> None:
        row = MapLayer.objects.get(slug="restaurant", spec="medium", profile=FULL)
        row.style_bindings = {**(row.style_bindings or {}), **_sample_values()}
        row.clean()
        # the field and the floor without a reader: harmless
        row.style_bindings = {
            **(row.style_bindings or {}),
            "raw_filter": lib.POI_RAW_COUNT_FILTER,
            "sort_key": lib._poi_sort_key(),
        }
        row.clean()

    def test_the_template_default_check(self) -> None:
        template = MapStyleTemplate.objects.get(
            slug=lib.POI_OVERLAY_TEMPLATE, profile=FULL
        )
        template.clean()
        assert template.bindings_schema is not None
        schema = deepcopy(template.bindings_schema)
        schema["raw_filter"]["default"] = lib.POI_DENSITY_SAMPLE_FILTER
        template.bindings_schema = schema
        from django.core.exceptions import ValidationError

        with pytest.raises(ValidationError) as excinfo:
            template.clean()
        assert "tile_extra_fields" in json.dumps(
            excinfo.value.message_dict, ensure_ascii=False
        )


class TestPresenceCopiesTheOverlay:
    def test_poi_tile_binding_keys_carry_the_field(self) -> None:
        assert "tile_extra_fields" in lib.POI_TILE_BINDING_KEYS
        for family in lib.POI_PRESENCE_FAMILIES:
            presence = lib.poi_presence_bindings(family)
            overlay = lib.poi_bindings(family)
            for key in lib.POI_TILE_BINDING_KEYS:
                assert presence[key] == overlay[key], (family, key)
            assert presence["sort_key"] == overlay["sort_key"]

    def test_bound_urls_are_equal(self) -> None:
        overlay = _bound("restaurant", **_sample_values())
        presence = _bound_presence("restaurant", **_sample_values())
        assert (
            presence["sources"]["wd-basemap-restaurant"]["tiles"]
            == overlay["sources"]["wd-restaurant"]["tiles"]
        )
        assert "isolation_m" in overlay["sources"]["wd-restaurant"]["tiles"][0]
        plain_overlay = _bound("restaurant")
        plain_presence = _bound_presence("restaurant")
        assert (
            plain_presence["sources"]["wd-basemap-restaurant"]["tiles"]
            == plain_overlay["sources"]["wd-restaurant"]["tiles"]
        )
        assert (
            "isolation_m" not in plain_overlay["sources"]["wd-restaurant"]["tiles"][0]
        )
