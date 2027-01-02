"""Style templates (openspec ``map-style-templates``, PR A): the mechanism.

Covers design D1/D2/D7/D8/D9/D10 of PR A — behaviour-neutral machinery:

* the pure binder (``binding.bind_style``): whole-node / inline / object-key
  substitution, subtree bindings, ``null`` removal, number/boolean
  formatting, key collisions, comment keys, unscanned subtrees, every
  error class with its key and path — and a DB-free parity proof on the
  twenty committed POI fixtures;
* the binding schema (declared keys, required keys, types, ranges,
  ``null`` only where the default is ``null``) and the effective values
  (built-ins ∪ defaults ∪ bindings, undeclared keys ignored);
* the model contract: the three-way style source, "bindings only when
  bound", "bound version empty", PROTECT, ``(slug, profile)`` uniqueness;
* ``clean()`` of bound rows and of templates (per-row stack on the bound
  document, defaults-only when unbound, stale keys prunable);
* ``effective_style()`` and its memo inputs;
* the seed-ownership state, stale-key pruning, the reserved ``layer.``
  parameter prefix and the parameter/binding token split;
* the schema-neutral ``map_templates_materialize`` command and migration
  ``0019`` in both directions on a seeded database.
"""

from __future__ import annotations

import io
import itertools
import json
import logging
import re
from collections.abc import Iterator
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from django.core.cache import cache
from django.core.exceptions import NON_FIELD_ERRORS, ValidationError
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import IntegrityError, connection, transaction
from django.db.migrations.executor import MigrationExecutor
from django.db.models import ProtectedError
from django.test import SimpleTestCase

from server.apps.basemaps import binding, resolution, validation
from server.apps.basemaps.models import (
    MapLayer,
    MapLayerAttribution,
    MapLayerParameter,
    MapParameter,
    MapStyleTemplate,
)
from server.apps.basemaps.seed_lib import AMENITY_OVERLAYS
from server.apps.basemaps.validation import SUBSET_REVISION
from server.apps.organizations.models import Organization

PARITY_DIR = (
    Path(__file__).resolve().parents[3]
    / "server"
    / "apps"
    / "basemaps"
    / "fixtures"
    / "style_parity"
)
MIGRATION_0018 = "0018_maplayer_icon_fk"
MIGRATION_0019 = "0019_mapstyletemplate_maplayer_style_template"
MODELS_LOGGER = "server.apps.basemaps.models"

#: A compact POI-shaped template exercising every token position.
TEMPLATE: dict[str, Any] = {
    "version": 8,
    "name": "{{layer.slug}}",
    "sources": {
        "wd-{{layer.slug}}": {
            "type": "vector",
            "tiles": [
                (
                    "{{env:MARTIN_TILE_URL}}/geoplaces/{z}/{x}/{y}.mlt"
                    "?category_tree={{layer.category_tree}}"
                    "&cluster_max_zoom={{layer.cluster_max_zoom}}"
                    "&max_label_zoom={{layer.max_label_zoom}}"
                    "&cache_ttl_days=1{{layer.tile_extra_params}}"
                )
            ],
            "encoding": "mlt",
            "minzoom": "{{layer.min_zoom}}",
            "maxzoom": "{{layer.max_zoom}}",
        }
    },
    "sprite": [
        {
            "id": "wd-sdf-{{layer.slug}}",
            "url": "{{env:MARTIN_TILE_URL}}/sdf_sprite/{{layer.slug}}",
        }
    ],
    "layers": [
        {
            "id": "wd-{{layer.slug}}",
            "type": "symbol",
            "source": "wd-{{layer.slug}}",
            "source-layer": "geoplaces",
            "filter": "{{layer.raw_filter}}",
            "layout": {
                "icon-image": "{{layer.icon_root}}:mono/amenity.{{layer.slug}}",
                "icon-size": "{{layer.icon_size}}",
                "icon-overlap": "{{layer.icon_overlap}}",
            },
            "paint": {
                "icon-opacity": ["step", ["zoom"], 0, "{{layer.max_label_zoom}}", 1]
            },
        }
    ],
}

SCHEMA: dict[str, dict[str, Any]] = {
    "category_tree": {"type": "string"},
    "cluster_max_zoom": {"type": "number", "min": 0, "max": 18},
    "max_label_zoom": {"type": "number", "min": 0, "max": 22},
    "tile_extra_params": {"type": "string", "default": ""},
    "raw_filter": {"type": "json", "default": ["==", ["get", "count"], 1]},
    "icon_root": {"type": "string", "default": "mono"},
    "icon_size": {"type": "number", "default": 1.0},
    "icon_overlap": {"type": "string", "default": None},
}

BINDINGS: dict[str, Any] = {
    "category_tree": "restaurant",
    "cluster_max_zoom": 7,
    "max_label_zoom": 11,
    "icon_root": "wd-sdf-restaurant",
}

COUNT_FILTER = ["==", ["get", "count"], 1]

#: The same grammar trimmed to the subset whitelist (subset-profile rows).
SUBSET_TEMPLATE: dict[str, Any] = {
    "version": 8,
    "name": "{{layer.slug}}",
    "sources": {
        "wd-{{layer.slug}}": {
            "type": "vector",
            "tiles": [
                (
                    "{{env:MARTIN_TILE_URL}}/geoplaces/{z}/{x}/{y}.mlt"
                    "?category_tree={{layer.category_tree}}"
                )
            ],
            "encoding": "mlt",
            "minzoom": "{{layer.min_zoom}}",
            "maxzoom": 14,
        }
    },
    "layers": [
        {
            "id": "wd-{{layer.slug}}",
            "type": "symbol",
            "source": "wd-{{layer.slug}}",
            "source-layer": "geoplaces",
            "layout": {
                "icon-image": "wd-{{layer.slug}}:mono/amenity.{{layer.slug}}",
                "icon-allow-overlap": True,
            },
            "paint": {
                "icon-opacity": ["case", ["has", "color"], ["get", "color"], "#718096"]
            },
        }
    ],
}

#: Declared by the seed-derived templates of the rollback tests (the band
#: values — the built-ins come from the row).
BAND_SCHEMA: dict[str, dict[str, Any]] = {
    "cluster_max_zoom": {"type": "number", "min": 0, "max": 18},
    "max_label_zoom": {"type": "number", "min": 0, "max": 22},
}

#: The parity proof's schema: the band keys plus the raw layer's own
#: floor and gate (``raw_filter`` is bound on the full profile only —
#: the subset's schema does not declare it, the binder then ignores it).
PARITY_SCHEMA: dict[str, dict[str, Any]] = {
    **BAND_SCHEMA,
    "raw_min_zoom": {"type": "integer", "min": 0, "max": 24},
    "raw_filter": {"type": "json"},
    "tile_extra_params": {"type": "string", "default": ""},
}


def _parity_bindings(spec: Any, profile: str) -> dict[str, Any]:
    """One group's POI bindings as the seed binds them (per profile: the
    full overlay graduates at the family's threshold from the transition
    zone's start; the subset twin keeps the old floor and the 101 URL)."""
    from server.apps.basemaps import seed_lib as lib

    values: dict[str, Any] = {
        "cluster_max_zoom": spec.cluster_max_zoom,
        "max_label_zoom": spec.max_label_zoom,
    }
    if profile == "full":
        values["raw_min_zoom"] = spec.raw_min_zoom
        values["raw_filter"] = lib.poi_raw_filter(spec)
        values["tile_extra_params"] = f"&importance_threshold={spec.graduation}"
    else:
        values["raw_min_zoom"] = spec.subset_raw_min_zoom
        values["tile_extra_params"] = lib.POI_TILE_EXTRA_PARAMS
    return values


_STYL_E003 = (
    "error[E003] sources.roads: vector source missing required field "
    '"url" or "tiles"\n  --> style.json\n'
)


def _fake_styl(returncode: int, stdout: str) -> Any:
    """A ``subprocess.run`` stand-in returning a canned completion."""

    def run(*args: Any, **kwargs: Any) -> Any:
        return SimpleNamespace(returncode=returncode, stdout=stdout, stderr="")

    return run


def _values(overrides: dict[str, Any] | None = None) -> dict[str, Any]:
    """Effective values for the test row's bindings, ``overrides`` on top."""
    return binding.effective_values(
        SCHEMA,
        BINDINGS if overrides is None else {**BINDINGS, **overrides},
        binding.builtin_binding_values("restaurant", 5.0, None),
    )


def _bind(document: Any = None, values: dict[str, Any] | None = None) -> dict[str, Any]:
    return binding.bind_style(
        TEMPLATE if document is None else document,
        _values() if values is None else values,
    )


_TEMPLATE_IDS = itertools.count(1)


def _make_template(**overrides: Any) -> MapStyleTemplate:
    # A fresh slug per call: ``(slug, profile)`` is unique.
    fields: dict[str, Any] = {
        "slug": f"test-template-{next(_TEMPLATE_IDS)}",
        "profile": "full",
        "version": "26.4.4",
        "document": deepcopy(TEMPLATE),
        "bindings_schema": deepcopy(SCHEMA),
    }
    fields.update(overrides)
    return MapStyleTemplate.objects.create(**fields)


def _bound_row(
    template: MapStyleTemplate,
    bindings: dict[str, Any] | None = None,
    **overrides: Any,
) -> MapLayer:
    """An UNSAVED bound row for ``clean()`` tests."""
    fields: dict[str, Any] = {
        "slug": "restaurant",
        "spec": "medium",
        "profile": template.profile,
        "min_zoom": 5.0,
        "style_template": template,
        "style_bindings": deepcopy(BINDINGS) if bindings is None else bindings,
    }
    fields.update(overrides)
    return MapLayer(**fields)


def _inline_row(**overrides: Any) -> dict[str, Any]:
    fields: dict[str, Any] = {
        "slug": "inline",
        "spec": "medium",
        "profile": "full",
        "style": {"version": 8, "sources": {}, "layers": []},
        "version": "26.4.4",
    }
    fields.update(overrides)
    return fields


def _errors(instance: MapLayer | MapStyleTemplate | MapParameter) -> dict[str, Any]:
    with pytest.raises(ValidationError) as excinfo:
        instance.clean()
    return excinfo.value.message_dict


def _template_of(row: MapLayer) -> MapStyleTemplate:
    template = row.style_template
    assert template is not None
    return template


def _served(row: MapLayer) -> dict[str, Any]:
    document = row.effective_style()
    assert document is not None
    return document


def _fresh(row: MapLayer) -> MapLayer:
    assert row.pk is not None
    return MapLayer.objects.get(pk=row.pk)


@pytest.fixture(autouse=True)
def _clean_cache() -> Iterator[None]:
    cache.clear()
    yield
    cache.clear()


# ── The binder ──────────────────────────────────────────────────────────


class BinderSubstitutionTests(SimpleTestCase):
    def test_whole_node_inline_and_key_substitution(self) -> None:
        bound = _bind()
        assert set(bound["sources"]) == {"wd-restaurant"}
        assert bound["name"] == "restaurant"
        # The column is a float; the whole-node value is the integer 5.
        assert bound["sources"]["wd-restaurant"]["minzoom"] == 5
        assert isinstance(bound["sources"]["wd-restaurant"]["minzoom"], int)
        assert bound["sprite"][0] == {
            "id": "wd-sdf-restaurant",
            "url": "{{env:MARTIN_TILE_URL}}/sdf_sprite/restaurant",
        }
        assert (
            bound["layers"][0]["layout"]["icon-image"]
            == "wd-sdf-restaurant:mono/amenity.restaurant"
        )
        tiles = bound["sources"]["wd-restaurant"]["tiles"][0]
        assert "&cluster_max_zoom=7&max_label_zoom=11&cache_ttl_days=1" in tiles

    def test_integral_float_renders_without_trailing_zero(self) -> None:
        document = {"a": "z{{layer.min_zoom}}", "b": "z{{layer.icon_size}}"}
        assert _bind(document) == {"a": "z5", "b": "z1"}

    def test_fractional_number_kept(self) -> None:
        values = _values({"icon_size": 1.25})
        document = {"a": "{{layer.icon_size}}", "b": "x{{layer.icon_size}}"}
        assert _bind(document, values) == {"a": 1.25, "b": "x1.25"}

    def test_booleans_render_true_false(self) -> None:
        schemaless = {"on": "{{layer.flag}}", "url": "?a={{layer.flag}}"}
        assert binding.bind_style(schemaless, {"flag": True}) == {
            "on": True,
            "url": "?a=true",
        }
        assert binding.bind_style(schemaless, {"flag": False}) == {
            "on": False,
            "url": "?a=false",
        }

    def test_whole_node_integral_float_becomes_integer(self) -> None:
        # The schema default 1.0 binds to the integer 1 (``5`` ≠ ``5.0`` in
        # the parity text).
        assert _bind()["layers"][0]["layout"]["icon-size"] == 1
        assert isinstance(_bind()["layers"][0]["layout"]["icon-size"], int)
        assert (
            binding.canonical_json(_bind()["layers"][0]["layout"]["icon-size"]) == "1"
        )

    def test_subtree_binding_is_inserted_as_is_and_never_resolved(self) -> None:
        subtree = [
            "all",
            ["==", ["get", "count"], 1],
            "{{poi.icon_scale}}",
            "{{env:MARTIN_TILE_URL}}",
        ]
        assert (
            _bind(values=_values({"raw_filter": subtree}))["layers"][0]["filter"]
            == subtree
        )  # the tokens inside survive verbatim — the pipeline resolves them …
        assert _bind()["layers"][0]["filter"] == COUNT_FILTER  # … as does the default

    def test_a_subtree_carrying_a_binding_token_is_rejected(self) -> None:
        # inserted as-is means never RESOLVED — a binding token inside a
        # value would reach the served document verbatim (the spec: no
        # binding token is ever served), so it is rejected, naming the key
        # and the node's path
        subtree = ["all", ["==", ["get", "count"], 1], "{{layer.undeclared}}"]
        with pytest.raises(binding.BindingTokenInValueError) as excinfo:
            _bind(values=_values({"raw_filter": subtree}))
        error = excinfo.value
        assert error.key == "raw_filter"
        assert error.path == "$.layers[0].filter"
        assert "{{layer.undeclared}}" in str(error)

    def test_bound_subtree_never_aliases_the_inputs(self) -> None:
        values = _values()
        template = deepcopy(TEMPLATE)
        bound = binding.bind_style(template, values)
        bound["layers"][0]["filter"].append("mutated")
        assert template["layers"][0]["filter"] == "{{layer.raw_filter}}"
        assert SCHEMA["raw_filter"]["default"] == COUNT_FILTER
        assert values["raw_filter"] == COUNT_FILTER

    def test_null_removes_a_property_and_keeps_the_parent(self) -> None:
        layout = _bind()["layers"][0]["layout"]
        assert "icon-overlap" not in layout  # the schema default is null
        assert set(layout) == {"icon-image", "icon-size"}

    def test_null_removes_an_array_element(self) -> None:
        # The row's max_zoom column is NULL.
        assert _bind({"stops": ["a", "{{layer.max_zoom}}", "b"]}) == {
            "stops": ["a", "b"]
        }

    def test_null_built_in_in_each_position(self) -> None:
        assert "maxzoom" not in _bind()["sources"]["wd-restaurant"]  # whole-node
        with pytest.raises(binding.NullBindingError) as inline:  # inline
            _bind({"a": "until {{layer.max_zoom}}"})
        assert inline.value.key == "max_zoom"
        with pytest.raises(binding.NullBindingError) as key:  # object key
            _bind({"z{{layer.max_zoom}}": 1})
        assert key.value.key == "max_zoom"

    def test_key_collision_after_substitution_is_an_error(self) -> None:
        document = {
            "sources": {
                "wd-{{layer.slug}}": {"type": "vector"},
                "wd-restaurant": {"type": "vector"},
            }
        }
        with pytest.raises(binding.KeyCollisionError):
            _bind(document)

    def test_comment_keys_pass_through_and_are_not_scanned(self) -> None:
        document = {
            "//": "the floor is {{layer.slug}} and {{layer.no_such_key}}",
            "//2": {"note": ["{{layer.min_zoom}}"]},
            "name": "{{layer.slug}}",
        }
        bound = _bind(document)
        assert bound == document | {"name": "restaurant"}
        # copied, never aliased: mutating the result leaves the template
        bound["//2"]["note"].append("mutated")
        assert document["//2"]["note"] == ["{{layer.min_zoom}}"]

    def test_a_tuple_binding_becomes_the_json_array_it_is(self) -> None:
        # a caller may pass tuples in Python; JSON has only arrays
        nested: dict[str, Any] = {"k": ({"z": (1,)},)}
        bound = binding.bind_style(
            {"a": "{{layer.x}}", "b": "{{layer.y}}"},
            {"x": (1, 2), "y": nested},
        )
        assert bound == {"a": [1, 2], "b": {"k": [{"z": [1]}]}}
        assert nested == {"k": ({"z": (1,)},)}  # the input is not rewritten

    def test_inputs_are_never_mutated(self) -> None:
        template = deepcopy(TEMPLATE)
        values = _values()
        snapshot = deepcopy(values)
        binding.bind_style(template, values)
        assert template == TEMPLATE
        assert values == snapshot

    def test_missing_key_is_reported_with_key_and_path(self) -> None:
        with pytest.raises(binding.MissingBindingError) as excinfo:
            _bind(values={"slug": "restaurant"})
        error = excinfo.value
        assert error.key == "category_tree"
        assert "{{layer.category_tree}}" in str(error)
        assert error.path == "$.sources.wd-{{layer.slug}}.tiles[0]"
        assert error.path in str(error)

    def test_non_scalar_inline_or_in_a_key_is_an_error(self) -> None:
        with pytest.raises(binding.NonScalarBindingError) as inline:
            _bind(values=_values({"category_tree": {"not": "a string"}}))
        assert inline.value.key == "category_tree"
        with pytest.raises(binding.NonScalarBindingError):
            _bind({"{{layer.raw_filter}}": 1})

    def test_a_key_that_is_exactly_a_token_takes_the_scalar_rendering(self) -> None:
        assert _bind({"{{layer.slug}}": 1, "{{layer.min_zoom}}": 2}) == {
            "restaurant": 1,
            "5": 2,
        }

    def test_document_must_be_an_object(self) -> None:
        with pytest.raises(binding.BindingError):
            binding.bind_style(["not", "an", "object"], {})

    def test_parameter_and_env_tokens_are_left_to_the_pipeline(self) -> None:
        document = {
            "a": "{{poi.icon_scale}}",
            "b": "{{env:MARTIN_TILE_URL}}/x",
            "c": "{{date}}",
        }
        assert _bind(document) == document


# A plain pytest class on purpose: ``SimpleTestCase`` methods cannot be
# parametrized.
class TestBinderTokenInValue:
    """A binding VALUE may not carry a binding token (review round 1,
    SF1): values are inserted as-is and never resolve tokens, so a token
    in a value — a whole-node string, a string used inline or in a key,
    any string inside a ``json`` subtree — would reach the served
    document verbatim. Rejected at bind time, naming the key and the
    path; the serve-time guard is the net beneath."""

    def test_a_whole_node_string_value_carrying_a_token_is_rejected(self) -> None:
        # the review's example: {"a": "{{layer.category_tree}}"} bound to
        # {"category_tree": "{{layer.slug}}"} used to yield {"a": "{{layer.slug}}"}
        with pytest.raises(binding.BindingTokenInValueError) as excinfo:
            binding.bind_style(
                {"a": "{{layer.category_tree}}"}, {"category_tree": "{{layer.slug}}"}
            )
        error = excinfo.value
        assert error.key == "category_tree"
        assert error.path == "$.a"
        assert "{{layer.slug}}" in str(error)
        # a malformed look-alike is rejected the same way (never served)
        with pytest.raises(binding.BindingTokenInValueError):
            binding.bind_style({"a": "{{layer.x}}"}, {"x": "{{layer.Foo}}"})
        # … a whitespace look-alike too (review nit: the plain "{{layer."
        # substring test let it through, inserted and served verbatim)
        with pytest.raises(binding.BindingTokenInValueError) as spaced:
            binding.bind_style({"a": "{{layer.x}}"}, {"x": "{{ layer.slug }}"})
        assert "{{ layer.slug }}" in str(spaced.value)

    def test_an_inline_value_carrying_a_token_names_the_nodes_path(self) -> None:
        # inline, in the tile URL of the test template
        with pytest.raises(binding.BindingTokenInValueError) as excinfo:
            _bind(values=_values({"category_tree": "x{{layer.slug}}"}))
        error = excinfo.value
        assert error.key == "category_tree"
        assert error.path == "$.sources.wd-{{layer.slug}}.tiles[0]"
        assert error.path in str(error)

    def test_a_key_position_value_names_the_keys_own_path(self) -> None:
        # a malformed KEY is reported at the key's own path too (review
        # nit: never with the parent object's path)
        with pytest.raises(binding.BindingTokenInValueError) as excinfo:
            _bind(
                {"k{{layer.category_tree}}": 1},
                _values({"category_tree": "{{layer.slug}}"}),
            )
        assert excinfo.value.key == "category_tree"
        assert excinfo.value.path == "$.k{{layer.category_tree}}"

    @pytest.mark.parametrize(
        "subtree",
        [
            pytest.param(["all", "{{layer.slug}}"], id="string-in-a-list"),
            pytest.param(
                {"filter": ["==", ["get", "x"], "{{layer.slug}}"]},
                id="string-nested-in-an-object",
            ),
            pytest.param({"{{layer.slug}}": 1}, id="object-key"),
            pytest.param((["match", ["get", "k"], ["{{layer.slug}}"]],), id="tuple"),
        ],
    )
    def test_any_string_inside_a_json_subtree_is_scanned(self, subtree: Any) -> None:
        with pytest.raises(binding.BindingTokenInValueError) as excinfo:
            _bind(values=_values({"raw_filter": subtree}))
        assert excinfo.value.key == "raw_filter"
        assert excinfo.value.path == "$.layers[0].filter"
        assert "{{layer.slug}}" in str(excinfo.value)

    def test_comment_subtrees_inside_a_json_value_are_not_scanned(self) -> None:
        subtree = {
            "//": "not a token: {{layer.note}}",
            "filter": ["==", ["get", "count"], 1],
        }
        assert (
            _bind(values=_values({"raw_filter": subtree}))["layers"][0]["filter"]
            == subtree
        )

    def test_parameter_and_env_tokens_inside_values_are_fine(self) -> None:
        value = "{{poi.icon_scale}}?u={{env:MARTIN_TILE_URL}}"
        assert binding.bind_style({"a": "{{layer.x}}"}, {"x": value}) == {"a": value}

    def test_a_schema_default_carrying_a_token_is_rejected(self) -> None:
        schema = {"x": {"type": "string", "default": "{{layer.slug}}"}}
        values = binding.effective_values(schema, None, {"slug": "restaurant"})
        with pytest.raises(binding.BindingTokenInValueError) as excinfo:
            binding.bind_style({"a": "{{layer.x}}"}, values)
        assert excinfo.value.key == "x"

    def test_a_builtin_carrying_a_token_is_rejected_too(self) -> None:
        with pytest.raises(binding.BindingTokenInValueError):
            binding.bind_style(
                {"a": "{{layer.x}}"}, {"x": "a{{layer.slug}}b", "slug": "{{layer.x}}"}
            )

    def test_a_token_assembled_from_fragments_is_a_token_not_a_malformed_one(
        self,
    ) -> None:
        # the value carries only "{{" — the well-formed token appears in
        # the OUTPUT; reported as the binding token it is, at the node's
        # path (never as "malformed ... expected key [a-z0-9_]+")
        with pytest.raises(binding.BindingTokenInValueError) as excinfo:
            _bind(
                {"a": "{{layer.category_tree}}layer.slug}}"},
                _values({"category_tree": "{{"}),
            )
        error = excinfo.value
        assert error.key == "slug"
        assert error.path == "$.a"
        assert "{{layer.slug}}" in str(error)
        assert "malformed" not in str(error)


class TestBinderMalformedToken:
    @pytest.mark.parametrize(
        "token",
        [
            "{{layer.Foo}}",
            "{{ layer.slug }}",
            "{{layer.some-key}}",
            "{{layer.slug",
            "{{layer.",
        ],
    )
    def test_malformed_lookalikes_are_rejected(self, token: str) -> None:
        with pytest.raises(binding.MalformedBindingTokenError):
            _bind({"a": token})
        with pytest.raises(binding.MalformedBindingTokenError):
            _bind({("wd-" + token): 1})
        # … and they are not tokens for the scan either.
        assert binding.binding_tokens({"a": token, ("wd-" + token): 1}) == set()

    def test_a_malformed_key_is_reported_at_the_keys_own_path(self) -> None:
        # review nit: an error about a KEY names that key's path, never
        # the parent object's
        with pytest.raises(binding.MalformedBindingTokenError) as key:
            _bind({"wd-{{layer.Foo}}": 1})
        assert key.value.path == "$.wd-{{layer.Foo}}"
        assert key.value.path in str(key.value)
        with pytest.raises(binding.MalformedBindingTokenError) as value:
            _bind({"sources": {"a": "x{{layer.Foo}}y"}})
        assert value.value.path == "$.sources.a"


class BinderTokenScanTests(SimpleTestCase):
    def test_tokens_come_from_values_and_keys_without_comments(self) -> None:
        document = {
            "wd-{{layer.slug}}": {"a": "{{layer.category_tree}}"},
            "b": "x{{layer.min_zoom}}y",
            "//": {"c": "{{layer.ignored}}"},
            "//x": "{{layer.ignored}}",
            "d": "{{poi.icon_scale}}",
        }
        assert binding.binding_tokens(document) == {"slug", "category_tree", "min_zoom"}
        assert binding.binding_tokens(None) == set()
        assert binding.binding_tokens([]) == set()


# ── Parity on the committed fixtures (DB-free) ──────────────────────────


def _fixture(group: str, profile: str) -> dict[str, Any]:
    return json.loads((PARITY_DIR / f"{group}--medium--{profile}.json").read_text())


def _templatize(
    document: dict[str, Any],
    slug: str,
    min_zoom: int,
    cluster_max_zoom: int,
    max_label_zoom: int,
    profile: str = "full",
) -> dict[str, Any]:
    """One group's POI document with its facts replaced by binding tokens:
    the group name (keys, whole values, inline), the floor (``minzoom``),
    the two tile-URL band numbers, the raw layer's label step — and the
    raw layer's own floor and gate (``raw_min_zoom`` / ``raw_filter``,
    group-specific since 2026-12-24: whole nodes, replaced by path) —
    which the hover plate carries a SECOND time (its raw branch, since
    2026-12-25: the same tokens, by path)."""
    from server.apps.basemaps import seed_lib as lib

    raw = next(layer for layer in document["layers"] if layer["id"] == f"wd-{slug}")
    spec = lib.AMENITY_OVERLAYS[slug]
    assert raw["minzoom"] == _parity_bindings(spec, profile)["raw_min_zoom"]
    raw_floor = raw["minzoom"]
    raw["minzoom"] = -1  # the raw floor: templatized by path below
    if profile == "full":
        assert raw["filter"] == lib.poi_raw_filter(spec)
        raw["filter"] = "raw-filter-placeholder"
        # the hover plate exists where either icon layer draws: its raw
        # branch is the raw floor + the raw filter, embedded
        hover = next(
            layer for layer in document["layers"] if layer["id"] == f"wd-{slug}-hover"
        )
        assert hover["filter"] == [
            "any",
            [">", ["get", "count"], 1],
            ["all", [">=", ["zoom"], raw_floor], lib.poi_raw_filter(spec)],
        ]
        hover["filter"][2][1][2] = -2  # the raw floor, a second time
        hover["filter"][2][2] = "raw-filter-placeholder"
    else:
        # the subset's raw filter stays static (no ``all`` / ``>=`` there)
        assert raw["filter"] == ["==", ["get", "count"], 1]

    def text(value: str) -> str:
        value = re.sub(
            r"&importance_threshold=\d+", "{{layer.tile_extra_params}}", value
        )
        return (
            value.replace(
                f"&cluster_max_zoom={cluster_max_zoom}",
                "&cluster_max_zoom={{layer.cluster_max_zoom}}",
            )
            .replace(
                f"&max_label_zoom={max_label_zoom}",
                "&max_label_zoom={{layer.max_label_zoom}}",
            )
            .replace(slug, "{{layer.slug}}")
        )

    def convert(node: Any, key: str | None) -> Any:
        if isinstance(node, dict):
            return {text(k): convert(v, k) for k, v in node.items()}
        if isinstance(node, list):
            if key == "text-opacity":
                return [
                    "{{layer.max_label_zoom}}" if v == max_label_zoom else v
                    for v in node
                ]
            return [convert(v, key) for v in node]
        if isinstance(node, str):
            return text(node)
        if key == "minzoom" and node == min_zoom:
            return "{{layer.min_zoom}}"
        return node

    converted = convert(document, None)
    assert isinstance(converted, dict)
    raw = next(
        layer for layer in converted["layers"] if layer["id"] == "wd-{{layer.slug}}"
    )
    assert raw["minzoom"] == -1
    raw["minzoom"] = "{{layer.raw_min_zoom}}"
    if profile == "full":
        assert raw["filter"] == "raw-filter-placeholder"
        raw["filter"] = "{{layer.raw_filter}}"
        hover = next(
            layer
            for layer in converted["layers"]
            if layer["id"] == "wd-{{layer.slug}}-hover"
        )
        assert hover["filter"][2][1][2] == -2
        assert hover["filter"][2][2] == "raw-filter-placeholder"
        hover["filter"][2][1][2] = "{{layer.raw_min_zoom}}"
        hover["filter"][2][2] = "{{layer.raw_filter}}"
    return converted


class TestBinderParityOnFixtures:
    """The binder is lossless on the real documents: ONE template derived
    from a group's committed parity fixture, bound with each group's band
    values, equals every one of the twenty fixtures (canonical JSON text —
    ``5`` ≠ ``5.0`` would fail).

    A plain pytest class on purpose: ``SimpleTestCase`` methods cannot be
    parametrized.
    """

    @pytest.mark.parametrize("profile", ["full", "subset"])
    def test_bound_equals_every_fixture(self, profile: str) -> None:
        reference = AMENITY_OVERLAYS["restaurant"]
        template = _templatize(
            _fixture("restaurant", profile),
            reference.subtree,
            reference.min_zoom,
            reference.cluster_max_zoom,
            reference.max_label_zoom,
            profile,
        )

        assert binding.binding_tokens(template) == {
            "slug",
            "min_zoom",
            "cluster_max_zoom",
            "max_label_zoom",
            "raw_min_zoom",
            "tile_extra_params",
            *(() if profile == "subset" else ("raw_filter",)),
        }
        for spec in AMENITY_OVERLAYS.values():
            values = binding.effective_values(
                PARITY_SCHEMA,
                _parity_bindings(spec, profile),
                binding.builtin_binding_values(
                    spec.subtree, float(spec.min_zoom), None
                ),
            )
            bound = binding.bind_style(template, values)
            assert binding.canonical_json(bound) == binding.canonical_json(
                _fixture(spec.subtree, profile)
            ), spec.subtree


# ── Values, digests, schema ─────────────────────────────────────────────


class EffectiveValuesTests(SimpleTestCase):
    def test_builtins_win_and_undeclared_keys_are_ignored(self) -> None:
        values = _values({"slug": "hijack", "bogus": 1, "cluster_max_zoom": 9})
        assert values["slug"] == "restaurant"
        assert "bogus" not in values
        assert values["max_zoom"] is None
        assert values["cluster_max_zoom"] == 9

    def test_binding_overrides_default_and_default_applies_otherwise(self) -> None:
        assert _values()["tile_extra_params"] == ""
        assert (
            _values({"tile_extra_params": "&importance_threshold=65"})[
                "tile_extra_params"
            ]
            == "&importance_threshold=65"
        )
        assert _values()["raw_filter"] == COUNT_FILTER

    def test_null_binding_is_a_value_not_an_omission(self) -> None:
        values = _values({"icon_overlap": None})
        assert values["icon_overlap"] is None

    def test_malformed_schema_entries_do_not_count_as_declared(self) -> None:
        schema: dict[str, Any] = {
            "ok": {"type": "string", "default": "x"},
            "bad": "string",
        }
        assert binding.declared_binding_keys(schema) == {"ok"}
        assert binding.declared_binding_keys(None) == frozenset()
        assert binding.effective_values(schema, {"bad": 1}, {}) == {"ok": "x"}

    def test_a_default_under_a_builtin_name_is_ignored_like_a_binding(self) -> None:
        """Review nit: bindings under a built-in name were skipped, schema
        defaults were not. Both are ignored now — the row's value always
        wins (such a schema is rejected by ``schema_errors`` anyway)."""
        schema: dict[str, Any] = {
            **SCHEMA,
            "slug": {"type": "string", "default": "hijack"},
            "min_zoom": {"type": "number", "default": 0},
        }
        builtins = {"slug": "restaurant", "min_zoom": 5.0, "max_zoom": None}
        values = binding.effective_values(
            schema, {"max_zoom": 3, "cluster_max_zoom": 8}, builtins
        )
        assert values["slug"] == "restaurant"  # the schema default did not win
        assert values["min_zoom"] == 5.0  # ditto
        assert values["max_zoom"] is None  # a binding under a built-in: ignored
        assert values["cluster_max_zoom"] == 8  # an ordinary binding still applies
        # without builtins the built-in names are simply absent — no
        # default fills them in; the ordinary defaults do
        defaulted = {key for key, entry in SCHEMA.items() if "default" in entry}
        assert set(binding.effective_values(schema, {}, {})) == defaulted
        assert any(
            "reserved built-in" in message for message in binding.schema_errors(schema)
        )


class DigestTests(SimpleTestCase):
    def test_canonical_json_is_sorted_compact_and_strict(self) -> None:
        assert binding.canonical_json({"b": 1, "a": [1, 2]}) == '{"a":[1,2],"b":1}'
        # STRICT about number types — the parity comparison relies on it
        assert binding.canonical_json({"a": 5}) != binding.canonical_json({"a": 5.0})

    def test_content_digest_is_key_order_independent_and_type_sensitive(self) -> None:
        assert binding.content_digest({"a": 1, "b": 2}) == binding.content_digest(
            {"b": 2, "a": 1}
        )
        assert binding.content_digest({"a": 5}) != binding.content_digest({"a": 6})
        assert len(binding.content_digest({"a": 5})) == 16

    def test_normalized_json_reads_integral_floats_as_integers(self) -> None:
        """Review round 3, B1: the fingerprints' canonical form. The admin
        editor's JSON round-trip stores ``5.0`` as ``5``; the digest and
        the seed's comparisons must read both as one content."""
        assert (
            binding.normalized_json({"b": 5.0, "a": [1.0, {"c": 2.5}], "d": -0.0})
            == '{"a":[1,{"c":2.5}],"b":5,"d":0}'
        )
        assert binding.normalized_json({"a": 5.0}) == binding.normalized_json({"a": 5})
        assert binding.content_digest({"a": 5.0}) == binding.content_digest({"a": 5})
        # everything else stays as strict as canonical_json
        assert binding.normalized_json({"a": True}) != binding.normalized_json({"a": 1})
        assert binding.normalized_json({"a": 5.5}) != binding.normalized_json({"a": 5})
        assert binding.normalized_json({"a": "5"}) != binding.normalized_json({"a": 5})
        assert binding.normalized_json({"a": None}) == '{"a":null}'
        assert binding.canonical_json({"a": 5.0}) == '{"a":5.0}'  # untouched

    def test_row_seeded_content_normalizes_empty_bindings(self) -> None:
        assert binding.row_seeded_content(
            MapLayer(style={"version": 8}, style_bindings={})
        ) == {"style": {"version": 8}, "bindings": None, "template": None}
        assert binding.row_seeded_content(
            MapLayer(style=None, style_bindings={"cluster_max_zoom": 7})
        ) == {"style": None, "bindings": {"cluster_max_zoom": 7}, "template": None}

    def test_row_seeded_content_names_the_template(self) -> None:
        """Review round 3, S4: WHICH template a row binds is part of its
        fingerprint — a curator's re-binding is an edit, an untouched row
        follows a seed-side change of template."""
        template = MapStyleTemplate(slug="poi-overlay", profile="full")
        bound = MapLayer(style_template=template, style_bindings=BINDINGS)
        assert binding.row_seeded_content(bound) == {
            "style": None,
            "bindings": BINDINGS,
            "template": ["poi-overlay", "full"],
        }
        rebound = MapLayer(
            style_template=MapStyleTemplate(slug="curator-poi", profile="full"),
            style_bindings=BINDINGS,
        )
        assert binding.content_digest(
            binding.row_seeded_content(rebound)
        ) != binding.content_digest(binding.row_seeded_content(bound))
        # the seed's own definition of the content — ONE shape for both sides
        assert binding.seeded_style_content(None, {}, ("poi-overlay", "full")) == {
            "style": None,
            "bindings": None,
            "template": ["poi-overlay", "full"],
        }
        inline = MapLayer(style=TEMPLATE, style_bindings=BINDINGS)
        assert binding.seeded_style_content(TEMPLATE, BINDINGS, None) == (
            binding.row_seeded_content(inline)
        )


class BindingSchemaTests(SimpleTestCase):
    def test_valid_schema_and_bindings_pass(self) -> None:
        assert binding.schema_errors(SCHEMA) == []
        assert binding.schema_errors(None) == []
        assert binding.binding_schema_errors(SCHEMA, BINDINGS) == []
        assert binding.binding_schema_errors(SCHEMA, None) != []  # required keys

    def test_schema_errors_name_the_key(self) -> None:
        empty: list[Any] = []
        schema: dict[str, Any] = {
            "slug": {"type": "string"},
            "Bad-Key": {"type": "string"},
            "colour": {"type": "tint", "label": "x"},
            "tree": {"type": "string", "min": 0, "default": 3},
            "size": {"type": "number", "max": "big"},
            "flat": "string",
            "list": empty,
        }
        errors = "\n".join(binding.schema_errors(schema))
        assert "slug: reserved built-in" in errors
        assert "'Bad-Key': binding keys use [a-z0-9_]+" in errors
        assert "colour: type must be one of" in errors
        assert "colour: unknown schema key(s) label" in errors
        assert "tree: min applies to type number or integer only" in errors
        assert "tree: default is invalid" in errors
        assert "size: max must be a number" in errors
        assert "flat: the schema entry must be an object" in errors
        assert "list: the schema entry must be an object" in errors
        assert binding.schema_errors(["not", "an object"]) == [
            "bindings_schema must be a JSON object"
        ]

    def test_binding_errors_name_the_key(self) -> None:
        schema = {
            "tree": {"type": "string"},
            "cmz": {"type": "number", "min": 0, "max": 18},
            "on": {"type": "boolean"},
            "flag": {"type": "json", "default": None},
            "strict": {"type": "json"},
            "slug": {"type": "string"},
        }
        errors = binding.binding_schema_errors(
            schema,
            {
                "bogus": 1,
                "cmz": "nine",
                "on": "yes",
                "flag": None,
                "strict": None,
                "slug": "x",
            },
        )
        assert "bogus: not declared by the template's bindings_schema" in errors
        assert "tree: required binding missing (no default)" in errors
        assert "cmz: expected number, got str" in errors
        assert "on: expected boolean, got str" in errors
        assert "strict: null is only valid where the schema default is null" in errors
        assert "slug: built-ins come from the row and cannot be bound" in errors
        assert "flag:" not in "\n".join(errors)  # null where the default is null

    def test_out_of_range_names_key_and_range(self) -> None:
        assert binding.binding_schema_errors(
            {"cluster_max_zoom": {"type": "number", "min": 0, "max": 18}},
            {"cluster_max_zoom": 19},
        ) == ["cluster_max_zoom: 19 is outside the allowed range 0–18"]

    def test_validate_bindings_raises_naming_the_keys(self) -> None:
        with pytest.raises(binding.BindingSchemaError) as excinfo:
            binding.validate_bindings(SCHEMA, {"cluster_max_zoom": 19})
        assert isinstance(excinfo.value, binding.BindingError)
        assert "cluster_max_zoom: 19 is outside the allowed range 0–18" in str(
            excinfo.value
        )
        assert "category_tree: required binding missing" in str(excinfo.value)

    def test_ignore_keys_skip_stale_ones_only(self) -> None:
        bindings = {"category_tree": "restaurant", "renamed_away": 1}
        assert "renamed_away: not declared by the template's bindings_schema" in (
            binding.binding_schema_errors(SCHEMA, bindings)
        )
        assert binding.binding_schema_errors(
            SCHEMA, bindings, ignore_keys={"renamed_away"}
        ) == [
            "cluster_max_zoom: required binding missing (no default)",
            "max_label_zoom: required binding missing (no default)",
        ]

    def test_bindings_must_be_an_object(self) -> None:
        assert binding.binding_schema_errors(SCHEMA, ["x"]) == [
            "bindings must be a JSON object"
        ]

    def test_integer_bindings_take_whole_numbers_only(self) -> None:
        """Review round 3, S5: ``integer`` — a whole number, never a bool
        (``12.5`` reached the tile URL and failed the tile function's
        ``::int`` cast); ``min``/``max`` apply; an integral float is one."""
        schema = {"zoom": {"type": "integer", "min": 0, "max": 18}}
        assert binding.schema_errors(schema) == []
        for value in (12, 12.0, 0, 18, -0.0):
            assert binding.binding_schema_errors(schema, {"zoom": value}) == [], value
        assert binding.binding_schema_errors(schema, {"zoom": 12.5}) == [
            "zoom: expected an integer, got float"
        ]
        assert binding.binding_schema_errors(schema, {"zoom": True}) == [
            "zoom: expected an integer, got bool"
        ]
        assert binding.binding_schema_errors(schema, {"zoom": "12"}) == [
            "zoom: expected an integer, got str"
        ]
        assert binding.binding_schema_errors(schema, {"zoom": 19}) == [
            "zoom: 19 is outside the allowed range 0–18"
        ]
        # the schema itself: a fractional or boolean default is rejected
        assert (
            binding.schema_errors(
                {"zoom": {"type": "integer", "min": 0, "max": 18, "default": 12.0}}
            )
            == []
        )
        assert binding.schema_errors(
            {"zoom": {"type": "integer", "default": 12.5}}
        ) == ["zoom: default is invalid — expected an integer, got float"]
        assert binding.schema_errors(
            {"zoom": {"type": "integer", "default": True}}
        ) == ["zoom: default is invalid — expected an integer, got bool"]
        # min/max belong to the numeric types only
        assert (
            "name: min applies to type number or integer only"
            in binding.schema_errors({"name": {"type": "string", "min": 0}})
        )
        assert "integer" in binding.BINDING_TYPES


# ── Validation token split ──────────────────────────────────────────────


class TokenSplitTests(SimpleTestCase):
    def test_unknown_tokens_are_parameters_only(self) -> None:
        document = {
            "a": "{{poi.icon_scale}}",
            "b": "{{layer.slug}}",
            "c": "x{{layer.min_zoom}}",
            "d": "{{huts.icon_scale}}",
        }
        assert validation.unknown_tokens(document) == {
            "poi.icon_scale",
            "huts.icon_scale",
        }
        assert validation.unknown_binding_tokens(document) == {"slug", "min_zoom"}
        assert validation.unknown_binding_tokens({"//": "{{layer.x}}"}) == set()


# ── Model contract (DB) ─────────────────────────────────────────────────


@pytest.mark.django_db
class TestDbConstraints:
    def test_exactly_one_style_source(self) -> None:
        MapLayer.objects.create(**_inline_row(slug="inline"))
        MapLayer.objects.create(
            slug="ext", spec="medium", style_url="https://example.org/s.json"
        )
        template = _make_template()
        MapLayer.objects.create(
            slug="bound",
            spec="medium",
            style_template=template,
            style_bindings=BINDINGS,
        )
        cases: list[tuple[str, dict[str, Any]]] = [
            ("none", {"style": None, "version": ""}),
            (
                "style+template",
                {"style_template": template, "style_bindings": BINDINGS},
            ),
            (
                "url+template",
                {
                    "style": None,
                    "version": "",
                    "style_url": "https://example.org/s.json",
                    "style_template": template,
                },
            ),
            ("style+url", {"style_url": "https://example.org/s.json"}),
        ]
        for slug, extra in cases:
            with transaction.atomic(), pytest.raises(IntegrityError):
                MapLayer.objects.create(**_inline_row(slug=slug, **extra))

    def test_bindings_require_a_template(self) -> None:
        with transaction.atomic(), pytest.raises(IntegrityError):
            MapLayer.objects.create(
                **_inline_row(slug="orphan", style_bindings={"category_tree": "x"})
            )
        template = _make_template()
        assert MapLayer.objects.create(
            slug="b1", spec="medium", style_template=template, style_bindings=BINDINGS
        ).pk
        assert MapLayer.objects.create(
            slug="b2", spec="medium", style_template=template
        ).pk

    def test_bound_rows_keep_no_version(self) -> None:
        template = _make_template()
        with transaction.atomic(), pytest.raises(IntegrityError):
            MapLayer.objects.create(
                slug="v", spec="medium", style_template=template, version="26.4.4"
            )
        assert MapLayer.objects.create(
            slug="nov", spec="medium", style_template=template
        ).pk

    def test_template_slug_profile_unique_and_profile_valid(self) -> None:
        _make_template(slug="pair", profile="full")
        _make_template(slug="pair", profile="subset")
        with transaction.atomic(), pytest.raises(IntegrityError):
            _make_template(slug="pair", profile="full")
        with transaction.atomic(), pytest.raises(IntegrityError):
            _make_template(slug="bad", profile="leaflet", bindings_schema=None)

    def test_referenced_template_is_protected(self) -> None:
        template = _make_template()
        MapLayer.objects.create(slug="bound", spec="medium", style_template=template)
        with pytest.raises(ProtectedError):
            template.delete()
        _make_template(slug="unused").delete()
        assert MapStyleTemplate.objects.filter(slug="unused").exists() is False
        assert template.bound_layers.get().slug == "bound"

    def test_rows_can_be_inserted_without_a_seed_digest(self) -> None:
        """Review round 3, B2: ``seed_digest`` carries a DATABASE default.
        The previous image (rollback step 2) does not know the column and
        inserts rows on this schema — its seed deletes and re-creates
        ``transport-stops [medium/full]`` on every run, its admin adds
        layers; a column default alone is dropped once ``AddField`` has
        run, so the insert used to fail after the delete had committed.
        Every other NOT NULL column without a DB default is named."""
        document = json.dumps({"version": 8, "sources": {}, "layers": []})
        with connection.cursor() as cursor:
            cursor.execute(
                "INSERT INTO basemaps_maplayer (created, modified, slug, spec, "
                'profile, role, name, description, icon_badge, "order", show, '
                "is_active, is_default, version, style) VALUES ("
                "now(), now(), 'raw-insert', 'medium', 'full', 'overlay', 'Raw', '', '', "
                "0, true, true, false, '26.4.4', %s::jsonb)",
                [document],
            )
            cursor.execute(
                "INSERT INTO basemaps_mapstyletemplate (created, modified, slug, "
                "profile, name, description, document, version) VALUES ("
                "now(), now(), 'raw-template', 'full', 'Raw', '', %s::jsonb, '26.4.4')",
                [document],
            )
        layer = MapLayer.objects.get(slug="raw-insert", spec="medium", profile="full")
        assert layer.seed_digest == "" and layer.seed_state() == ""
        template = MapStyleTemplate.objects.get(slug="raw-template")
        assert template.seed_digest == "" and template.seed_state() == ""
        # the default is the column's, not only the model's
        with connection.cursor() as cursor:
            for table in ("basemaps_maplayer", "basemaps_mapstyletemplate"):
                cursor.execute(
                    "SELECT column_default FROM information_schema.columns "
                    "WHERE table_name = %s AND column_name = 'seed_digest'",
                    [table],
                )
                default = cursor.fetchone()[0]
                assert default is not None and "''" in default, (table, default)


# ── MapLayer.clean() ────────────────────────────────────────────────────


@pytest.mark.django_db
class TestBoundLayerClean:
    def test_a_valid_bound_row_passes_full_clean(self) -> None:
        _bound_row(_make_template()).full_clean()  # fields, clean, unique, constraints

    def test_profile_mismatch_names_the_profiles(self) -> None:
        errors = _errors(_bound_row(_make_template(), profile="subset"))
        assert "Profile mismatch" in errors["style_template"][0]
        assert "'subset'" in errors["style_template"][0]
        assert "'full'" in errors["style_template"][0]

    def test_undeclared_binding_is_rejected_naming_the_key(self) -> None:
        errors = _errors(_bound_row(_make_template(), {**BINDINGS, "bogus": 1}))
        assert any("bogus: not declared" in m for m in errors["style_bindings"])

    def test_missing_required_binding_is_rejected_naming_the_key(self) -> None:
        errors = _errors(_bound_row(_make_template(), {"cluster_max_zoom": 7}))
        assert (
            "category_tree: required binding missing (no default)"
            in (errors["style_bindings"])
        )
        assert (
            "max_label_zoom: required binding missing (no default)"
            in (errors["style_bindings"])
        )

    def test_out_of_range_and_mistyped_bindings_name_the_key(self) -> None:
        errors = _errors(
            _bound_row(_make_template(), {**BINDINGS, "cluster_max_zoom": 19})
        )
        assert (
            "cluster_max_zoom: 19 is outside the allowed range 0–18"
            in (errors["style_bindings"])
        )
        errors = _errors(_bound_row(_make_template(), {**BINDINGS, "icon_root": 5}))
        assert "icon_root: expected string, got int" in errors["style_bindings"]

    def test_a_fractional_or_boolean_zoom_binding_is_rejected_naming_the_key(
        self,
    ) -> None:
        """Review round 3, S5: the zoom bindings are ``integer`` — ``12.5``
        used to pass ``clean()`` and failed the tile function's ``::int``
        cast on every tile; a bool is not a zoom either."""
        template = _make_template(
            bindings_schema={
                **SCHEMA,
                "cluster_max_zoom": {"type": "integer", "min": 0, "max": 18},
            }
        )
        errors = _errors(_bound_row(template, {**BINDINGS, "cluster_max_zoom": 12.5}))
        assert (
            "cluster_max_zoom: expected an integer, got float"
            in errors["style_bindings"]
        )
        errors = _errors(_bound_row(template, {**BINDINGS, "cluster_max_zoom": True}))
        assert (
            "cluster_max_zoom: expected an integer, got bool"
            in errors["style_bindings"]
        )
        errors = _errors(_bound_row(template, {**BINDINGS, "cluster_max_zoom": "12"}))
        assert (
            "cluster_max_zoom: expected an integer, got str" in errors["style_bindings"]
        )
        # whole numbers bind — the integer and the integral float alike
        _bound_row(template, {**BINDINGS, "cluster_max_zoom": 12}).clean()
        _bound_row(template, {**BINDINGS, "cluster_max_zoom": 12.0}).clean()

    def test_a_tile_extra_params_value_the_tile_function_cannot_cast_is_rejected(
        self,
    ) -> None:
        """Review round 3, S5: the values inside ``tile_extra_params`` are
        checked against what the tile function casts them to — an integer
        for every forwarded parameter but the float ``cluster_radius_m``."""
        template = _make_template()
        errors = _errors(
            _bound_row(
                template,
                {**BINDINGS, "tile_extra_params": "&importance_threshold=65.5"},
            )
        )
        assert any(
            "tile_extra_params: importance_threshold='65.5' is not an integer"
            in message
            for message in errors["style_bindings"]
        ), errors
        errors = _errors(
            _bound_row(
                template,
                {**BINDINGS, "tile_extra_params": "&cluster_ref_zoom=eight"},
            )
        )
        assert "cluster_ref_zoom='eight' is not an integer" in " ".join(
            errors["style_bindings"]
        )
        errors = _errors(
            _bound_row(
                template,
                {**BINDINGS, "tile_extra_params": "&cluster_radius_m=wide"},
            )
        )
        assert "cluster_radius_m='wide' is not a number" in " ".join(
            errors["style_bindings"]
        )
        # a repeated parameter is ambiguous
        errors = _errors(
            _bound_row(
                template,
                {
                    **BINDINGS,
                    "tile_extra_params": "&importance_threshold=60&importance_threshold=70",
                },
            )
        )
        assert "'importance_threshold' is set more than once" in " ".join(
            errors["style_bindings"]
        )
        # whole integers and the float radius reach the tile function
        _bound_row(
            template,
            {
                **BINDINGS,
                "tile_extra_params": (
                    "&importance_threshold=65&cluster_ref_zoom=8&cluster_radius_m=5000.5"
                ),
            },
        ).clean()

    def test_null_binding_only_where_the_default_is_null(self) -> None:
        _bound_row(_make_template(), {**BINDINGS, "icon_overlap": None}).clean()
        errors = _errors(_bound_row(_make_template(), {**BINDINGS, "icon_root": None}))
        assert (
            "icon_root: null is only valid where the schema default is null"
            in (errors["style_bindings"])
        )

    def test_version_on_a_bound_row_is_rejected(self) -> None:
        errors = _errors(_bound_row(_make_template(), version="26.4.4"))
        assert "keep no rules version" in errors["version"][0]

    def test_bindings_without_a_template_are_rejected(self) -> None:
        row = MapLayer(
            **_inline_row(slug="orphan", style_bindings={"category_tree": "x"})
        )
        assert (
            "only allowed on template-bound rows" in _errors(row)["style_bindings"][0]
        )

    def test_style_source_exclusivity_names_the_sources(self) -> None:
        template = _make_template()
        assert (
            "got none"
            in _errors(MapLayer(slug="none", spec="medium", version=""))["style"][0]
        )
        both = _errors(_bound_row(template, **_inline_row()))
        assert "got style, style_template" in both["style"][0]

    def test_the_bound_document_runs_the_stack(self) -> None:
        broken = deepcopy(TEMPLATE)
        broken["version"] = 9
        errors = _errors(_bound_row(_make_template(document=broken)))
        assert "style version must be 8" in errors["style"][0]

    def test_the_bound_document_runs_the_subset_walker(self) -> None:
        template = _make_template(
            profile="subset",
            document=deepcopy(SUBSET_TEMPLATE),
            bindings_schema={"category_tree": {"type": "string"}},
            version=SUBSET_REVISION,
        )
        bindings = {"category_tree": "restaurant"}
        _bound_row(template, bindings).clean()
        filled = deepcopy(SUBSET_TEMPLATE)
        filled["layers"].append(
            {"id": "x", "type": "fill", "source": "wd-{{layer.slug}}"}
        )
        template.document = filled
        assert (
            "is not whitelisted" in _errors(_bound_row(template, bindings))["style"][0]
        )

    def test_a_parameter_of_the_template_must_be_linked(self) -> None:
        document = deepcopy(TEMPLATE)
        document["layers"][0]["layout"]["icon-size"] = "{{poi.icon_scale}}"
        template = _make_template(document=document)
        errors = _errors(_bound_row(template))
        assert "Unknown parameter token(s): {{poi.icon_scale}}" in errors["style"]
        # The link exists only once the row has a pk — the documented
        # two-step save.
        row = MapLayer.objects.create(
            slug="linked",
            spec="medium",
            min_zoom=5.0,
            style_template=template,
            style_bindings=BINDINGS,
        )
        parameter = MapParameter.objects.create(slug="poi.icon_scale", default=1)
        MapLayerParameter.objects.create(layer=row, parameter=parameter)
        _fresh(row).full_clean()

    def test_the_templates_ignore_list_governs_styl(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(validation, "_styl_binary", lambda: "/usr/bin/styl")
        monkeypatch.setattr(validation.subprocess, "run", _fake_styl(1, _STYL_E003))
        template = _make_template()
        assert "E003" in _errors(_bound_row(template))["style"][0]
        template.styl_ignored_rules = ["E003"]
        _bound_row(template).clean()
        # The ROW's own list does not govern a bound document.
        template.styl_ignored_rules = None
        row = _bound_row(template, styl_ignored_rules=["E003"])
        assert "E003" in _errors(row)["style"][0]

    def test_an_undeclared_template_token_fails_the_bound_row(self) -> None:
        document = deepcopy(TEMPLATE)
        document["name"] = "{{layer.title}}"
        template = _make_template(document=document)  # an ORM write bypasses clean()
        errors = _errors(_bound_row(template))
        assert errors["style"] == [
            (
                "Binding failed: binding {{layer.title}} at $.name has no value — the "
                "row does not bind a required key, or the template does not declare it"
            )
        ]

    def test_the_attribution_requirement_is_a_non_field_error(self) -> None:
        """Review nit: ``clean()`` reported a missing attribution under
        ``"attributions"`` — an inline formset, not a form field, so the
        admin's ``ModelForm._update_errors`` raised on the key (a 500).
        Bound rows reach the check through the EFFECTIVE document's
        sources (``_has_external_sources``); the error must be a
        non-field one, which the admin renders."""
        document = deepcopy(TEMPLATE)
        document["sources"]["wd-{{layer.slug}}"]["tiles"] = [
            "https://tiles.example.org/geoplaces/{z}/{x}/{y}.pbf"
        ]
        template = _make_template(document=document)
        row = _bound_row(template)
        row.clean()  # unsaved: the requirement is gated on ``pk``
        row.save()
        assert not row.attributions.exists()
        assert row._has_external_sources()
        errors = _errors(row)
        assert set(errors) == {NON_FIELD_ERRORS}
        assert "require at least one attribution" in errors[NON_FIELD_ERRORS][0]
        # the same shape on an inline row (the pre-existing path)
        inline = MapLayer(
            **_inline_row(
                style={
                    "version": 8,
                    "sources": {
                        "ext": {
                            "type": "vector",
                            "tiles": ["https://x.example.org/{z}/{x}/{y}.pbf"],
                        }
                    },
                    "layers": [],
                }
            )
        )
        inline.save()
        assert set(_errors(inline)) == {NON_FIELD_ERRORS}
        # … and an attributed row passes
        organization = Organization.objects.create(slug="zz-test-org", name="ZZ")
        MapLayerAttribution.objects.create(layer=row, organization=organization)
        row.clean()


@pytest.mark.django_db
class TestInlineRowClean:
    def test_an_inline_document_may_not_carry_a_binding_token(self) -> None:
        errors = _errors(MapLayer(**_inline_row(style=deepcopy(TEMPLATE))))
        assert "resolve only in style templates" in errors["style"][0]
        assert "{{layer.slug}}" in errors["style"][0]

    def test_the_inline_stack_is_unchanged(self) -> None:
        MapLayer(**_inline_row()).clean()
        errors = _errors(MapLayer(**_inline_row(version="")))
        assert "Inline styles must record the rules version" in errors["version"][0]
        assert (
            "style version must be 8"
            in _errors(MapLayer(**_inline_row(style={"version": 9})))["style"][0]
        )


# ── MapStyleTemplate.clean() ────────────────────────────────────────────


def _subset_template(**overrides: Any) -> MapStyleTemplate:
    fields: dict[str, Any] = {
        "profile": "subset",
        "document": deepcopy(SUBSET_TEMPLATE),
        "bindings_schema": {"category_tree": {"type": "string"}},
        "version": SUBSET_REVISION,
    }
    fields.update(overrides)
    return _make_template(**fields)


@pytest.mark.django_db
class TestStyleTemplateClean:
    def test_a_valid_template_passes_full_clean(self) -> None:
        _make_template().full_clean()

    def test_undeclared_token_is_rejected_naming_the_key(self) -> None:
        schema = {k: v for k, v in SCHEMA.items() if k != "icon_root"}
        errors = _errors(_make_template(bindings_schema=schema))
        assert errors["document"] == [
            (
                "Undeclared binding key(s): {{layer.icon_root}} — declare each in "
                "bindings_schema (built-ins excepted)."
            )
        ]

    def test_a_declared_builtin_or_unknown_type_is_rejected(self) -> None:
        errors = _errors(
            _make_template(bindings_schema={**SCHEMA, "slug": {"type": "string"}})
        )
        assert "slug: reserved built-in" in errors["bindings_schema"][0]
        errors = _errors(
            _make_template(bindings_schema={**SCHEMA, "tint": {"type": "colour"}})
        )
        assert "tint: type must be one of" in errors["bindings_schema"][0]

    def test_version_is_required_and_shaped(self) -> None:
        assert (
            "Templates must record the rules version"
            in _errors(_make_template(version=""))["version"][0]
        )
        assert "dotted decimals" in _errors(_make_template(version="v8"))["version"][0]

    def test_the_document_must_be_an_object(self) -> None:
        assert (
            "must be a JSON object"
            in _errors(_make_template(document=["x"]))["document"][0]
        )

    def test_an_edit_that_breaks_one_bound_layer_is_rejected_naming_it(self) -> None:
        template = _subset_template()
        MapLayer.objects.create(
            slug="restaurant",
            spec="medium",
            profile="subset",
            style_template=template,
            style_bindings={"category_tree": "restaurant"},
        )
        template.full_clean()  # the stored document binds every bound row cleanly
        broken = deepcopy(SUBSET_TEMPLATE)
        broken["layers"].append(
            {"id": "x", "type": "fill", "source": "wd-{{layer.slug}}"}
        )
        template.document = broken
        errors = _errors(template)
        assert len(errors["document"]) == 1
        assert errors["document"][0].startswith("restaurant [medium/subset]: ")
        assert "is not whitelisted" in errors["document"][0]

    def test_a_broken_edit_names_every_active_bound_layer(self) -> None:
        template = _make_template()
        for slug, category in (("a", "a"), ("b", "b")):
            MapLayer.objects.create(
                slug=slug,
                spec="medium",
                style_template=template,
                style_bindings={**BINDINGS, "category_tree": category},
            )
        MapLayer.objects.create(
            slug="off",
            spec="medium",
            is_active=False,
            style_template=template,
            style_bindings=BINDINGS,
        )
        broken = deepcopy(TEMPLATE)
        broken["version"] = 9
        template.document = broken
        errors = _errors(template)
        assert [m.split(":", 1)[0] for m in errors["document"]] == [
            "a [medium/full]",
            "b [medium/full]",
        ]  # inactive rows are not document-validated …

    def test_inactive_bound_rows_still_need_every_required_key(self) -> None:
        template = _make_template()
        MapLayer.objects.create(
            slug="off",
            spec="medium",
            is_active=False,
            style_template=template,
            style_bindings=BINDINGS,
        )
        template.full_clean()  # … but their bindings stay checked against the schema.
        template.bindings_schema = {**SCHEMA, "new_required": {"type": "string"}}
        errors = _errors(template)
        assert (
            "off [medium/full]: new_required: required binding missing (no default)"
            in (errors["document"])
        )

    def test_unlinked_parameters_are_reported_per_bound_layer(self) -> None:
        template = _make_template()
        row = MapLayer.objects.create(
            slug="restaurant",
            spec="medium",
            style_template=template,
            style_bindings=BINDINGS,
        )
        assert row.pk is not None
        document = deepcopy(TEMPLATE)
        document["layers"][0]["layout"]["icon-size"] = "{{poi.icon_scale}}"
        template.document = document
        assert _errors(template)["document"] == [
            "restaurant [medium/full]: Unknown parameter token(s): {{poi.icon_scale}}"
        ]

    def test_with_no_bound_layer_the_defaults_are_validated(self) -> None:
        # Every required key has a default, so the defaults-only document
        # can be bound — and is validated with the template profile's stack.
        with_defaults = {
            **SCHEMA,
            "category_tree": {"type": "string", "default": "restaurant"},
            "cluster_max_zoom": {"type": "number", "min": 0, "max": 18, "default": 7},
            "max_label_zoom": {"type": "number", "min": 0, "max": 22, "default": 11},
        }
        _make_template(bindings_schema=with_defaults).full_clean()
        broken = deepcopy(TEMPLATE)
        broken["version"] = 9
        assert (
            "style version must be 8"
            in _errors(_make_template(document=broken, bindings_schema=with_defaults))[
                "document"
            ][0]
        )

    def test_defaults_only_skips_the_document_check_when_a_key_has_no_default(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        schema = {"category_tree": {"type": "string"}}  # required, no default
        broken = {"version": 9, "name": "{{layer.category_tree}}"}
        with caplog.at_level(logging.WARNING, logger=MODELS_LOGGER):
            _make_template(
                document=broken, bindings_schema=schema, slug="skipped"
            ).full_clean()
        assert "document validation skipped" in caplog.text
        assert "{{layer.category_tree}}" in caplog.text

    def test_defaults_only_still_rejects_real_authoring_errors(self) -> None:
        # A malformed token or a key collision is not "a missing default".
        assert (
            "malformed binding token"
            in _errors(_make_template(document={"version": 8, "a": "{{layer.Foo}}"}))[
                "document"
            ][0]
        )
        schema = {
            "a": {"type": "string", "default": "x"},
            "b": {"type": "string", "default": "x"},
        }
        document = {"version": 8, "k{{layer.a}}": 1, "k{{layer.b}}": 2}
        assert (
            "key collision"
            in _errors(_make_template(document=document, bindings_schema=schema))[
                "document"
            ][0]
        )

    def test_placeholder_builtins_bind_inline_and_in_keys(self) -> None:
        # No row exists yet: concrete placeholder built-ins let the
        # defaults-only document bind wherever a built-in is used.
        _make_template(
            document={
                "version": 8,
                "sources": {"wd-{{layer.slug}}": {"type": "vector"}},
                "layers": [
                    {"id": "x", "type": "symbol", "source": "wd-{{layer.slug}}"}
                ],
                "sprite": "z{{layer.max_zoom}}",
            },
            bindings_schema=None,
            slug="placeholders",
        ).full_clean()

    def test_stale_keys_on_bound_rows_are_not_rejected(self) -> None:
        template = _make_template()
        MapLayer.objects.create(
            slug="restaurant",
            spec="medium",
            min_zoom=5.0,
            style_template=template,
            style_bindings={**BINDINGS, "icon_root": "custom"},
        )
        template.full_clean()  # icon_root is referenced and bound: fine …
        document = deepcopy(TEMPLATE)
        document["layers"][0]["layout"]["icon-image"] = "{{layer.slug}}"
        template.document = document
        template.bindings_schema = {k: v for k, v in SCHEMA.items() if k != "icon_root"}
        # … and once the document stops referencing it, the stored key is
        # merely stale (prunable), not a rejection.
        template.full_clean()

    def test_a_required_rename_is_rejected_until_every_row_provides_it(self) -> None:
        template = _make_template()
        MapLayer.objects.create(
            slug="restaurant",
            spec="medium",
            min_zoom=5.0,
            style_template=template,
            style_bindings=BINDINGS,
        )
        document = deepcopy(TEMPLATE)
        document["name"] = "{{layer.title}}"
        schema = {**SCHEMA, "title": {"type": "string"}}
        template.document = document
        template.bindings_schema = schema
        errors = _errors(template)
        assert (
            "restaurant [medium/full]: title: required binding missing (no default)"
            in (errors["document"])
        )
        # A default lets every row provide the new key; the old one goes stale.
        template.bindings_schema = {
            **schema,
            "title": {"type": "string", "default": "x"},
        }
        template.full_clean()

    def test_a_tile_extra_params_default_naming_a_non_forwarded_param_is_rejected(
        self,
    ) -> None:
        """Review nit: the forwarded-params rule (design D6) applies to the
        schema DEFAULT too — it is what every row that does not bind the
        key serves."""
        bad = {
            **SCHEMA,
            "tile_extra_params": {
                "type": "string",
                "default": "&cluster_low_zoom_offset=4",
            },
        }
        errors = _errors(_make_template(bindings_schema=bad, slug="gate-default"))
        assert (
            "tile_extra_params: default — 'cluster_low_zoom_offset' is not a "
            "cluster parameter the frontend forwards"
            in " ".join(errors["bindings_schema"])
        )
        # a forwarded parameter passes, as does the seed's empty default
        forwarded = {
            **SCHEMA,
            "tile_extra_params": {
                "type": "string",
                "default": "&importance_threshold=65",
            },
        }
        _make_template(bindings_schema=forwarded, slug="gate-default-ok").full_clean()
        _make_template(
            bindings_schema=deepcopy(SCHEMA), slug="gate-default-seed"
        ).full_clean()
        # the type-less null default is the binder's business, not the
        # schema's: the schema rule accepts it (it removes a whole node)
        null_default = {
            **SCHEMA,
            "tile_extra_params": {"type": "string", "default": None},
        }
        assert binding.schema_errors(null_default) == []
        unsaved = MapStyleTemplate(
            slug="gate-null",
            profile="full",
            version="26.4.4",
            bindings_schema=null_default,
        )
        assert unsaved._tile_extra_params_default_problems() == []
        # … while the same rule names a non-forwarded default, exactly
        unsaved.bindings_schema = bad
        assert unsaved._tile_extra_params_default_problems() == [
            (
                "tile_extra_params: default — 'cluster_low_zoom_offset' is not a cluster "
                "parameter the frontend forwards on cluster clicks (allowed: "
                "cluster_max_zoom, cluster_radius_m, cluster_ref_zoom, importance_threshold, "
                "plus the non-cluster isolation_floor)"
            )
        ]

    def test_an_integer_default_must_be_a_whole_number(self) -> None:
        """Review round 3, S5: ``MapStyleTemplate.clean()`` checks the schema
        DEFAULT of an ``integer`` key — it is what every row that does not
        bind the key serves."""
        errors = _errors(
            _make_template(
                slug="fractional-default",
                bindings_schema={
                    **SCHEMA,
                    "cluster_max_zoom": {
                        "type": "integer",
                        "min": 0,
                        "max": 18,
                        "default": 12.5,
                    },
                },
            )
        )
        assert (
            "cluster_max_zoom: default is invalid — expected an integer, got float"
            in errors["bindings_schema"]
        )
        errors = _errors(
            _make_template(
                slug="boolean-default",
                bindings_schema={
                    **SCHEMA,
                    "cluster_max_zoom": {"type": "integer", "default": True},
                },
            )
        )
        assert (
            "cluster_max_zoom: default is invalid — expected an integer, got bool"
            in errors["bindings_schema"]
        )
        _make_template(
            slug="whole-default",
            bindings_schema={
                **SCHEMA,
                "cluster_max_zoom": {
                    "type": "integer",
                    "min": 0,
                    "max": 18,
                    "default": 12.0,
                },
            },
        ).full_clean()

    def test_a_tile_extra_params_default_the_tile_function_cannot_cast_is_rejected(
        self,
    ) -> None:
        """Review round 3, S5: the value rule reaches the schema default."""
        bad = {
            **SCHEMA,
            "tile_extra_params": {
                "type": "string",
                "default": "&importance_threshold=65.5",
            },
        }
        errors = _errors(_make_template(bindings_schema=bad, slug="gate-cast"))
        assert (
            "tile_extra_params: default — importance_threshold='65.5' is not an "
            "integer" in " ".join(errors["bindings_schema"])
        )
        repeated = {
            **SCHEMA,
            "tile_extra_params": {
                "type": "string",
                "default": "&importance_threshold=65&importance_threshold=70",
            },
        }
        errors = _errors(_make_template(bindings_schema=repeated, slug="gate-repeat"))
        assert "'importance_threshold' is set more than once" in " ".join(
            errors["bindings_schema"]
        )
        fine = {
            **SCHEMA,
            "tile_extra_params": {
                "type": "string",
                "default": "&importance_threshold=65&cluster_radius_m=5000.5",
            },
        }
        _make_template(bindings_schema=fine, slug="gate-cast-ok").full_clean()

    def test_the_in_memory_template_is_the_subject(self) -> None:
        template = _make_template()
        MapLayer.objects.create(
            slug="restaurant",
            spec="medium",
            min_zoom=5.0,
            style_template=template,
            style_bindings=BINDINGS,
        )
        template.bindings_schema = {
            **SCHEMA,
            "cluster_max_zoom": {"type": "number", "max": 6},
        }
        errors = _errors(template)  # the STORED schema allows 7; the edited one not
        assert errors["document"][0].startswith(
            "restaurant [medium/full]: cluster_max_zoom: 7 is outside the allowed range"
        )


# ── effective_style() and its memo ──────────────────────────────────────


@pytest.mark.django_db
class TestEffectiveStyle:
    def test_inline_external_and_missing_sources(self) -> None:
        inline = MapLayer(style={"version": 8})
        assert inline.effective_style() == {"version": 8}
        assert inline.rules_version == ""
        assert inline.effective_styl_ignored is None
        assert inline.is_bound is False
        assert MapLayer(
            style={"version": 8}, styl_ignored_rules=["E003"]
        ).effective_styl_ignored == ["E003"]
        external = MapLayer(style_url="https://example.org/s.json", version="")
        assert external.effective_style() is None
        assert MapLayer(slug="x").effective_style() is None

    def test_a_bound_row_serves_its_bound_document(self) -> None:
        template = _make_template(styl_ignored_rules=["E003"])
        row = MapLayer.objects.create(
            slug="restaurant",
            spec="medium",
            min_zoom=5.0,
            style_template=template,
            style_bindings=BINDINGS,
        )
        assert row.is_bound is True
        document = _served(row)
        assert set(document["sources"]) == {"wd-restaurant"}
        assert row.rules_version == "26.4.4"
        assert row.effective_styl_ignored == ["E003"]
        # No token is left — the bound document is a plain style.
        assert binding.binding_tokens(document) == set()
        assert "icon-overlap" not in document["layers"][0]["layout"]

    def test_builtins_follow_the_row(self) -> None:
        template = _make_template()
        row = MapLayer.objects.create(
            slug="restaurant",
            spec="medium",
            min_zoom=9.0,
            style_template=template,
            style_bindings=BINDINGS,
        )
        assert _served(row)["sources"]["wd-restaurant"]["minzoom"] == 9
        MapLayer.objects.filter(pk=row.pk).update(min_zoom=8.0)
        assert _served(_fresh(row))["sources"]["wd-restaurant"]["minzoom"] == 8

    def test_binder_errors_surface_as_binding_error(self) -> None:
        template = _make_template()
        row = MapLayer.objects.create(
            slug="restaurant", spec="medium", min_zoom=5.0, style_template=template
        )
        with pytest.raises(binding.MissingBindingError):
            row.effective_style()
        with pytest.raises(binding.BindingError):
            binding.bound_document_cache_key(MapLayer(slug="unbound"))

    def test_token_scans_fall_back_to_the_inputs_and_never_raise(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        template = _make_template()
        row = MapLayer.objects.create(
            slug="restaurant", spec="medium", min_zoom=5.0, style_template=template
        )
        with pytest.raises(binding.BindingError):
            row.effective_style()
        scanned: list[Any] = []
        real = resolution.missing_env_names

        def spy(document: Any) -> set[str]:
            scanned.append(document)
            return real(document)

        monkeypatch.setattr(resolution, "missing_env_names", spy)
        assert isinstance(row.missing_env(), set)
        # The fallback scanned the template's document (the inputs superset).
        assert scanned and scanned[0]["template"] == TEMPLATE
        assert row._has_external_sources() is False

    def test_undeclared_stored_keys_are_ignored_at_bind_time(self) -> None:
        template = _make_template()
        row = MapLayer.objects.create(
            slug="restaurant",
            spec="medium",
            min_zoom=5.0,
            style_template=template,
            style_bindings={**BINDINGS, "bogus": "x"},
        )
        assert "bogus" not in binding.effective_binding_values(row)
        assert set(_served(row)["sources"]) == {"wd-restaurant"}
        assert "style_bindings" in _errors(row)  # … but the save gate rejects them


class _BindSpy:
    """Counting stand-in for ``binding.bind_style`` — the memo's only cost."""

    def __init__(self) -> None:
        self.real = binding.bind_style
        self.calls = 0

    def __call__(self, document: Any, values: dict[str, Any]) -> dict[str, Any]:
        self.calls += 1
        return self.real(document, values)


@pytest.fixture
def bind_spy(monkeypatch: pytest.MonkeyPatch) -> Iterator[_BindSpy]:
    spy = _BindSpy()
    monkeypatch.setattr(binding, "bind_style", spy)
    yield spy


@pytest.mark.django_db
class TestEffectiveStyleMemo:
    def _row(self, **overrides: Any) -> MapLayer:
        fields: dict[str, Any] = {
            "slug": "restaurant",
            "spec": "medium",
            "min_zoom": 5.0,
            "style_template": _make_template(),
            "style_bindings": deepcopy(BINDINGS),
        }
        fields.update(overrides)
        return MapLayer.objects.create(**fields)

    def test_the_first_read_binds_and_later_reads_are_memoized(
        self, bind_spy: _BindSpy
    ) -> None:
        row = self._row()
        first = _served(row)
        assert bind_spy.calls == 1
        assert _served(_fresh(row)) == first
        assert bind_spy.calls == 1

    def test_a_returned_document_cannot_corrupt_the_memo(
        self, bind_spy: _BindSpy
    ) -> None:
        expected = bind_spy.real(TEMPLATE, _values())  # not through the spy
        row = self._row()
        _served(row)["sources"]["wd-restaurant"]["tiles"].append("mutated")
        _served(row)["layers"][0]["layout"].clear()
        assert _served(_fresh(row)) == expected
        assert bind_spy.calls == 1

    def test_the_memo_rekeys_on_a_template_edit(self, bind_spy: _BindSpy) -> None:
        row = self._row()
        _served(row)
        template = _template_of(row)
        template.document = deepcopy(TEMPLATE) | {"name": "{{layer.category_tree}}"}
        template.save(update_fields=["document"])
        document = _served(_fresh(row))
        assert bind_spy.calls == 2
        assert document["name"] == "restaurant"

    def test_the_memo_rekeys_on_a_binding_edit(self, bind_spy: _BindSpy) -> None:
        row = self._row()
        _served(row)
        MapLayer.objects.filter(pk=row.pk).update(
            style_bindings={**BINDINGS, "cluster_max_zoom": 6}
        )
        document = _served(_fresh(row))
        assert bind_spy.calls == 2
        assert "&cluster_max_zoom=6" in document["sources"]["wd-restaurant"]["tiles"][0]

    def test_the_memo_rekeys_on_a_builtin_change(self, bind_spy: _BindSpy) -> None:
        row = self._row()
        _served(row)
        MapLayer.objects.filter(pk=row.pk).update(min_zoom=8.0)
        document = _served(_fresh(row))
        assert bind_spy.calls == 2
        assert document["sources"]["wd-restaurant"]["minzoom"] == 8

    def test_the_memo_rekeys_on_a_changed_schema_default(
        self, bind_spy: _BindSpy
    ) -> None:
        row = self._row()
        _served(row)
        template = _template_of(row)
        template.bindings_schema = {
            **SCHEMA,
            "tile_extra_params": {"type": "string", "default": "&x=1"},
        }
        template.save(update_fields=["bindings_schema"])
        document = _served(_fresh(row))
        assert bind_spy.calls == 2
        assert document["sources"]["wd-restaurant"]["tiles"][0].endswith(
            "&cache_ttl_days=1&x=1"
        )

    def test_the_memo_rekeys_on_a_binding_revision_bump(
        self, bind_spy: _BindSpy
    ) -> None:
        row = self._row()
        _served(row)
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(binding, "BINDING_REVISION", binding.BINDING_REVISION + 1)
            _served(_fresh(row))
        assert bind_spy.calls == 2

    def test_rows_with_equal_inputs_share_one_entry(self, bind_spy: _BindSpy) -> None:
        row = self._row()
        template = _template_of(row)
        twin = self._row(spec="high", style_template=template)
        assert _served(row) == _served(twin)
        assert bind_spy.calls == 1
        # A different built-in is a different document (and a different entry).
        other = self._row(spec="low", min_zoom=9.0, style_template=template)
        assert _served(other)["sources"]["wd-restaurant"]["minzoom"] == 9
        assert bind_spy.calls == 2

    def test_the_template_digest_is_memoized_per_instance(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Review nit: ``template_document_digest`` is computed once per
        template instance — not on every token, cache key and document
        read of a bound row; saving or reloading the row drops the memo."""
        from server.apps.basemaps import api

        digested: list[Any] = []
        real_digest = binding.content_digest

        def counting_digest(value: Any) -> str:
            digested.append(value)
            return real_digest(value)

        monkeypatch.setattr(binding, "content_digest", counting_digest)
        row = self._row()
        template = _template_of(row)
        assert row.style_template is template  # one shared instance

        def document_digests() -> int:
            # the binding-values digests are small key maps; a document is
            # the only thing digested here that carries a style version
            return sum(
                1
                for value in digested
                if isinstance(value, dict) and "version" in value
            )

        for _ in range(3):
            binding.template_document_digest(template)
            binding.bound_document_cache_key(row)
            api._binding_inputs(row)
        assert document_digests() == 1

        # assigning a new document in memory drops the memo (no save) —
        # a row bound to this very instance must re-key on it
        template.document = deepcopy(TEMPLATE) | {"name": "edited"}
        binding.template_document_digest(template)
        assert document_digests() == 2

        template.save(update_fields=["document"])
        binding.template_document_digest(template)
        assert document_digests() == 3  # recomputed once after the save

        template.refresh_from_db()
        binding.template_document_digest(template)
        assert document_digests() == 4  # … and once after a reload
        binding.invalidate_template_digest(template)
        binding.template_document_digest(template)
        assert document_digests() == 5

    def test_the_memo_uses_the_style_body_ttl(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from server.apps.basemaps import api

        monkeypatch.setattr(api, "STYLE_CACHE_TTL", 1234)
        timeouts: list[Any] = []
        real_set = cache.set

        def spy_set(
            key: str, value: Any, timeout: int | None = None, **kw: Any
        ) -> None:
            timeouts.append(timeout)
            real_set(key, value, timeout=timeout, **kw)

        monkeypatch.setattr(cache, "set", spy_set)
        _served(self._row())
        assert timeouts == [1234]


# ── Seed state, stale keys, reserved prefix ─────────────────────────────


@pytest.mark.django_db
class TestSeedState:
    def test_layer_seed_state(self) -> None:
        template = _make_template()
        row = MapLayer.objects.create(
            slug="restaurant",
            spec="medium",
            min_zoom=5.0,
            style_template=template,
            style_bindings=BINDINGS,
        )
        assert row.seed_state() == ""
        MapLayer.objects.filter(pk=row.pk).update(
            seed_digest=binding.content_digest(binding.row_seeded_content(row))
        )
        assert _fresh(row).seed_state() == "seeded"
        MapLayer.objects.filter(pk=row.pk).update(
            style_bindings={**BINDINGS, "cluster_max_zoom": 6}
        )
        assert _fresh(row).seed_state() == "customized"
        inline_style: dict[str, Any] = {"version": 8, "sources": {}, "layers": []}
        inline = MapLayer.objects.create(
            **_inline_row(
                slug="inline",
                style=inline_style,
                seed_digest=binding.content_digest(
                    binding.seeded_style_content(inline_style, None, None)
                ),
            )
        )
        assert inline.seed_state() == "seeded"
        assert _fresh(row).rules_version == "26.4.4"  # the template's, for bound rows

    def test_template_seed_state(self) -> None:
        template = _make_template()
        assert template.seed_state() == ""
        template.seed_digest = binding.content_digest(
            binding.template_seeded_content(template.document, template.bindings_schema)
        )
        assert template.seed_state() == "seeded"
        template.document = deepcopy(TEMPLATE) | {"name": "edited"}
        assert template.seed_state() == "customized"

    def test_a_schema_only_template_edit_is_customized(self) -> None:
        """Review nit: the fingerprint covers ``document`` AND
        ``bindings_schema`` — a schema edit (a default, a range) changes
        what the bound rows serve as much as a document edit, so it reads
        customized (reported, left untouched) instead of being silently
        reverted by the next seed."""
        template = _make_template()
        template.seed_digest = binding.content_digest(
            binding.template_seeded_content(template.document, template.bindings_schema)
        )
        template.bindings_schema = {
            **SCHEMA,
            "cluster_max_zoom": {"type": "number", "min": 0, "max": 18, "default": 7},
        }
        assert template.seed_state() == "customized"
        template.bindings_schema = deepcopy(SCHEMA)
        assert template.seed_state() == "seeded"  # put back: seeded again
        template.bindings_schema = None
        assert template.seed_state() == "customized"


@pytest.mark.django_db
class TestPruneStaleBindings:
    def test_stale_keys_are_pruned_and_reported(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        template = _make_template()
        row = MapLayer.objects.create(
            slug="restaurant",
            spec="medium",
            min_zoom=5.0,
            style_template=template,
            style_bindings={**BINDINGS, "icon_overlap": None},
        )
        other = MapLayer.objects.create(
            slug="tourism",
            spec="medium",
            min_zoom=5.0,
            style_template=template,
            style_bindings={
                **BINDINGS,
                "category_tree": "tourism",
                "icon_overlap": None,
            },
        )
        document = deepcopy(TEMPLATE)
        document["layers"][0]["layout"].pop("icon-overlap")
        template.document = document
        template.save(update_fields=["document"])  # the admin saves, then prunes
        with caplog.at_level(logging.WARNING, logger=MODELS_LOGGER):
            pruned = template.prune_stale_bindings()
        assert pruned == {(row, "icon_overlap"), (other, "icon_overlap")}
        assert _fresh(row).style_bindings == BINDINGS
        assert _fresh(other).style_bindings == {**BINDINGS, "category_tree": "tourism"}
        assert (
            "pruned stale binding key(s) icon_overlap from layer restaurant"
            in caplog.text
        )
        assert template.prune_stale_bindings() == set()  # idempotent

    def test_an_unsaved_template_prunes_nothing(self) -> None:
        # The admin's "add template" path: full_clean() runs before the pk
        # exists — no reverse relation may be touched, the defaults bind.
        document: dict[str, Any] = {
            "version": 8,
            "name": "{{layer.slug}}",
            "sources": {},
            "layers": [],
        }
        template = MapStyleTemplate(
            slug="x", profile="full", version="26.4.4", document=document
        )
        template.full_clean()
        assert template.prune_stale_bindings() == set()


@pytest.mark.django_db
class TestReservedParameterPrefix:
    @pytest.mark.parametrize("slug", ["layer.slug", "layer.", "layer.anything"])
    def test_the_prefix_is_rejected(self, slug: str) -> None:
        assert "reserved" in _errors(MapParameter(slug=slug))["slug"][0]

    def test_other_slugs_pass(self) -> None:
        MapParameter(slug="poi.icon_scale").clean()
        MapParameter(slug="layers.slug").clean()


# ── Rollback: the materialize command and migration 0019 ────────────────


def _stored_style(row: MapLayer) -> dict[str, Any]:
    style = row.style
    assert isinstance(style, dict)
    return style


def _seed_and_bind_poi() -> tuple[
    dict[tuple[str, str], dict[str, Any]], dict[str, MapStyleTemplate]
]:
    """Seed the catalog (the seed binds the twenty POI rows to
    ``poi-overlay`` and ten presence rows to ``poi-presence``), then re-bind
    the twenty POI rows to seed-derived test templates through the ORM;
    returns the documents they served before."""
    call_command("map_seed", verbosity=0)
    originals: dict[tuple[str, str], dict[str, Any]] = {}
    for spec in AMENITY_OVERLAYS.values():
        for profile in ("full", "subset"):
            row = MapLayer.objects.get(
                slug=spec.subtree, spec="medium", profile=profile
            )
            served = row.effective_style()
            assert served is not None
            originals[(spec.subtree, profile)] = served
    reference = AMENITY_OVERLAYS["restaurant"]
    templates: dict[str, MapStyleTemplate] = {}
    for profile in ("full", "subset"):
        templates[profile] = MapStyleTemplate.objects.create(
            slug=f"test-poi-{profile}",
            profile=profile,
            version=MapLayer.objects.get(
                slug="restaurant", spec="medium", profile=profile
            ).rules_version,
            styl_ignored_rules=["E777"] if profile == "full" else None,
            document=_templatize(
                deepcopy(originals[("restaurant", profile)]),
                reference.subtree,
                reference.min_zoom,
                reference.cluster_max_zoom,
                reference.max_label_zoom,
                profile,
            ),
            bindings_schema=deepcopy(PARITY_SCHEMA),
        )
    for spec in AMENITY_OVERLAYS.values():
        for profile in ("full", "subset"):
            bindings = _parity_bindings(spec, profile)
            MapLayer.objects.filter(
                slug=spec.subtree, spec="medium", profile=profile
            ).update(
                style=None,
                version="",
                styl_ignored_rules=None,
                style_template=templates[profile],
                style_bindings=bindings,
            )
    return originals, templates


def _assert_served_equal(originals: dict[tuple[str, str], dict[str, Any]]) -> None:
    """Serve-time parity: every bound row's document equals the inline
    document the seed wrote for it."""
    for (group, profile), original in originals.items():
        row = MapLayer.objects.get(slug=group, spec="medium", profile=profile)
        served = binding.canonical_json(_served(row))
        assert served == binding.canonical_json(original), group


def _assert_materialized(
    originals: dict[tuple[str, str], dict[str, Any]], *, still_bound: int = 0
) -> None:
    """Every formerly bound row is inline again with its last bound document;
    exactly ``still_bound`` rows (those that could not be bound) stay bound."""
    assert MapLayer.objects.filter(style_template__isnull=False).count() == still_bound
    for (group, profile), original in originals.items():
        row = MapLayer.objects.get(slug=group, spec="medium", profile=profile)
        assert binding.canonical_json(_stored_style(row)) == binding.canonical_json(
            original
        ), group
        assert row.version and row.style_template_id is None
        assert row.style_bindings is None


@pytest.mark.django_db
class TestMaterializeCommand:
    def test_bound_rows_become_inline_idempotently(self) -> None:
        originals, templates = _seed_and_bind_poi()
        _assert_served_equal(originals)
        # a bound row reports its TEMPLATE's rules version (any full row does)
        row = MapLayer.objects.get(slug="restaurant", spec="medium", profile="full")
        assert row.rules_version == templates["full"].version

        out, err = io.StringIO(), io.StringIO()
        call_command("map_templates_materialize", stdout=out, stderr=err)
        _assert_materialized(originals)
        for profile in ("full", "subset"):
            row = MapLayer.objects.get(
                slug="restaurant", spec="medium", profile=profile
            )
            assert row.styl_ignored_rules == templates[profile].styl_ignored_rules
        # 20 POI rows + the ten presence rows the seed binds to poi-presence
        assert "30 of 30 template-bound row(s) materialized" in out.getvalue()
        assert (
            "materialized restaurant [medium/full] ← test-poi-full [full]"
            in out.getvalue()
        )
        # Review round 3, S3: the fingerprint FOLLOWS the content. The three
        # presence rows were untouched since the seed (their digest still
        # matched) and now carry the digest of the inline document they
        # received — a roll-forward's seed reads them as untouched and binds
        # them again. The twenty POI rows were re-bound through the ORM (a
        # curator's re-binding: their digest still names the seed's
        # template) — customized, they keep that stale digest, so the next
        # seed run reports them detached instead of re-binding them unasked.
        presence = MapLayer.objects.filter(role=MapLayer.Role.presence).exclude(
            slug__in=("transport-stops-presence", "accommodations-presence")
        )
        assert presence.count() == 10  # tier A + the seven low-tier rows
        for row in presence:
            assert not row.is_bound and row.seed_state() == "seeded", row.slug
            assert row.seed_digest == binding.content_digest(
                binding.row_seeded_content(row)
            )
        for group, profile in originals:
            row = MapLayer.objects.get(slug=group, spec="medium", profile=profile)
            assert row.seed_state() == "customized", (group, profile)
            assert row.seed_digest != binding.content_digest(
                binding.row_seeded_content(row)
            )
        assert "10 row(s) keep a matching seed fingerprint" in out.getvalue()
        assert "20 customized row(s) keep a stale fingerprint" in out.getvalue()
        assert err.getvalue() == ""

        # Idempotent: nothing left to do, nothing written.
        before = dict(MapLayer.objects.values_list("pk", "modified").order_by("pk"))
        out = io.StringIO()
        call_command("map_templates_materialize", stdout=out)
        assert "nothing to materialize" in out.getvalue()
        assert (
            dict(MapLayer.objects.values_list("pk", "modified").order_by("pk"))
            == before
        )

    def test_a_row_that_cannot_be_bound_is_left_bound_and_fails_the_run(self) -> None:
        originals, _templates = _seed_and_bind_poi()
        tourism = MapLayer.objects.get(slug="tourism", spec="medium", profile="full")
        MapLayer.objects.filter(pk=tourism.pk).update(
            style_bindings={}
        )  # required keys
        out, err = io.StringIO(), io.StringIO()
        with pytest.raises(CommandError, match="1 template-bound row"):
            call_command("map_templates_materialize", stdout=out, stderr=err)
        row = MapLayer.objects.get(pk=tourism.pk)
        assert row.style_template_id is not None and row.style is None
        assert "NOT materialized tourism [medium/full]" in err.getvalue()
        # Postgres reorders JSONB keys, so whichever required key is met
        # first is named — the tile-URL band or the label step.
        assert "{{layer." in err.getvalue() and "has no value" in err.getvalue()
        del originals[("tourism", "full")]
        _assert_materialized(originals, still_bound=1)
        assert "29 of 30" in out.getvalue()

    def test_an_unbound_catalog_is_a_no_op(self) -> None:
        call_command("map_seed", verbosity=0)
        # The seed binds rows (POI overlays, presence) — materialize once so
        # the catalog is unbound, then the command has nothing to do.
        call_command("map_templates_materialize", stdout=io.StringIO())
        before = list(
            MapLayer.objects.order_by("pk").values_list(
                "pk", "style", "version", "modified"
            )
        )
        out = io.StringIO()
        call_command("map_templates_materialize", stdout=out)
        assert "No template-bound rows" in out.getvalue()
        assert (
            list(
                MapLayer.objects.order_by("pk").values_list(
                    "pk", "style", "version", "modified"
                )
            )
            == before
        )


_NEW_CONSTRAINTS = {
    "style_source_exactly_one",
    "bindings_require_template",
    "bound_version_empty",
}


def _xor_violations() -> int:
    """Rows violating the pre-template constraint ``style_xor_style_url``."""
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT count(*) FROM basemaps_maplayer WHERE NOT ("
            "(style IS NOT NULL AND style_url IS NULL) OR "
            "(style IS NULL AND style_url IS NOT NULL))"
        )
        row = cursor.fetchone()
    return int(row[0]) if row else 0


def _three_way_violations() -> int:
    """Rows violating ``style_source_exactly_one``."""
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT count(*) FROM basemaps_maplayer WHERE NOT ("
            "(style IS NOT NULL AND style_url IS NULL AND style_template_id IS NULL) OR "
            "(style IS NULL AND style_url IS NOT NULL AND style_template_id IS NULL) OR "
            "(style IS NULL AND style_url IS NULL AND style_template_id IS NOT NULL))"
        )
        row = cursor.fetchone()
    return int(row[0]) if row else 0


def _maplayer_constraints() -> set[str]:
    with connection.cursor() as cursor:
        names = connection.introspection.get_constraints(cursor, "basemaps_maplayer")
    return set(names)


def _table_exists(name: str) -> bool:
    with connection.cursor() as cursor:
        return name in connection.introspection.table_names(cursor)


def _migrate_to(target: str) -> None:
    MigrationExecutor(connection).migrate([("basemaps", target)])


@pytest.mark.django_db(transaction=True)
class TestMigrationBothWays:
    def test_backward_materializes_and_forward_only_restores_the_schema(self) -> None:
        originals, _templates = _seed_and_bind_poi()
        assert _three_way_violations() == 0
        names = _maplayer_constraints()
        assert _NEW_CONSTRAINTS <= names and "style_xor_style_url" not in names

        _migrate_to(MIGRATION_0018)

        # The pre-template schema is back and holds for EVERY row.
        names = _maplayer_constraints()
        assert "style_xor_style_url" in names and not _NEW_CONSTRAINTS & names
        assert _xor_violations() == 0
        assert _table_exists("basemaps_mapstyletemplate") is False
        state = MigrationExecutor(connection).loader.project_state(
            [("basemaps", MIGRATION_0018)]
        )
        historical = state.apps.get_model("basemaps", "MapLayer")
        assert not any(
            f.name == "style_template" for f in historical._meta.get_fields()
        )
        for (group, profile), original in originals.items():
            row = historical.objects.get(slug=group, spec="medium", profile=profile)
            assert binding.canonical_json(row.style) == binding.canonical_json(
                original
            ), group
            assert row.version == ("26.4.4" if profile == "full" else SUBSET_REVISION)
            assert row.styl_ignored_rules == (["E777"] if profile == "full" else None)

        # Forward again is schema-only: no template is invented, no bound
        # row appears, every row keeps the document it had.
        _migrate_to(MIGRATION_0019)
        names = _maplayer_constraints()
        assert _NEW_CONSTRAINTS <= names and "style_xor_style_url" not in names
        assert _three_way_violations() == 0
        assert MapStyleTemplate.objects.count() == 0
        assert not MapLayer.objects.filter(style_template__isnull=False).exists()
        _assert_materialized(originals)

    def test_a_bound_row_that_cannot_bind_aborts_the_reverse_atomically(self) -> None:
        originals, _templates = _seed_and_bind_poi()
        tourism = MapLayer.objects.get(slug="tourism", spec="medium", profile="full")
        MapLayer.objects.filter(pk=tourism.pk).update(style_bindings={})
        with transaction.atomic(), pytest.raises(RuntimeError, match="tourism"):
            _migrate_to(MIGRATION_0018)
        # Nothing moved: the schema and every row are as before.
        assert _NEW_CONSTRAINTS <= _maplayer_constraints()
        # 20 POI rows + 10 presence rows; poi-overlay ×2, poi-presence, and
        # the two test templates
        assert MapLayer.objects.filter(style_template__isnull=False).count() == 30
        assert MapStyleTemplate.objects.count() == 5
        assert MapLayer.objects.get(pk=tourism.pk).style is None
        del originals[("tourism", "full")]
        _assert_served_equal(originals)
