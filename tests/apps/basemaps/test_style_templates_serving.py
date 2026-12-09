"""Serving template-bound layers (openspec ``map-style-templates``).

PR A's serving half — design D2/D8/D9 and the spec requirements
"Binding tokens and resolution", "Template and bound-document
validation" (the watcher/verifier probes) and the map-style-api delta
"Caching and API contract":

* the style endpoint serves the EFFECTIVE document — the template bound
  to the row's values — complete in resolved mode and without any
  ``{{layer.`` in tokenized mode; the catalog reports the template's
  rules ``version`` and serializes no binding;
* ``style_version``, the rendered-body cache key, the detail ETag and
  the catalog version fold the template inputs: a template edit
  rotates every bound layer's token/body/ETag while its row is
  untouched, a binding edit rotates only that layer, a built-in
  (``min_zoom``) change is folded through the binding values digest;
* the immutable stamp only on a matching ``?v=``;
* the serve-time guard: every binder error class makes the layer
  unservable like an env-gated one (absent / 404 / one warning naming
  the layer and the reason), and a presence block that cannot be bound
  is skipped while the basemap still serves;
* the sprite/font watcher and the external-asset verifier collect their
  probes from bound documents.

The seed still writes the POI rows inline in PR A: every bound row
here is built with the ORM.
"""

from __future__ import annotations

import itertools
import json
import logging
import re
from collections.abc import Callable, Iterator
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from django.core.cache import cache
from django.test import Client

from server.apps.basemaps import api, binding, tile_assets
from server.apps.basemaps.models import (
    MapLayer,
    MapLayerParameter,
    MapParameter,
    MapStyleTemplate,
)
from server.apps.envvars.models import EnvVar

API_LOGGER = "server.apps.basemaps.api"
TILE_ORIGIN = "https://tiles.test"
TEMPLATE_VERSION = "26.4.4"

#: A compact POI-shaped template exercising every token position, with
#: one parameter token (the user-facing knob) next to the bindings.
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
            "promoteId": "slug",
        }
    },
    "sprite": [
        {
            "id": "wd-sdf-{{layer.slug}}",
            "url": "{{env:MARTIN_TILE_URL}}/sdf_sprite/{{layer.slug}}",
        }
    ],
    "glyphs": "{{env:MARTIN_TILE_URL}}/font/{fontstack}/{range}",
    "layers": [
        {
            "id": "wd-{{layer.slug}}",
            "type": "symbol",
            "source": "wd-{{layer.slug}}",
            "source-layer": "geoplaces",
            "filter": "{{layer.raw_filter}}",
            "layout": {
                "icon-image": "{{layer.icon_root}}:mono/amenity.{{layer.slug}}",
                "icon-size": "{{poi.icon_scale}}",
                "icon-overlap": "{{layer.icon_overlap}}",
                "text-field": ["get", "name"],
                "text-font": ["Noto Sans Regular"],
            },
            "paint": {
                "icon-opacity": ["step", ["zoom"], 0, "{{layer.max_label_zoom}}", 1],
                "text-opacity": 1,
            },
        }
    ],
    "metadata": {"wd:slot_layers": ["wd-{{layer.slug}}"]},
}

SCHEMA: dict[str, dict[str, Any]] = {
    "category_tree": {"type": "string"},
    "cluster_max_zoom": {"type": "number", "min": 0, "max": 18},
    "max_label_zoom": {"type": "number", "min": 0, "max": 22},
    "tile_extra_params": {"type": "string", "default": ""},
    "raw_filter": {"type": "json", "default": ["==", ["get", "count"], 1]},
    "icon_root": {"type": "string", "default": "mono"},
    "icon_overlap": {"type": "string", "default": None},
}

#: The band values of three POI groups (name/description would stay on
#: the row as catalog fields).
GROUPS: dict[str, dict[str, Any]] = {
    "restaurant": {
        "category_tree": "restaurant",
        "cluster_max_zoom": 7,
        "max_label_zoom": 11,
        "icon_root": "wd-sdf-restaurant",
    },
    "tourism": {
        "category_tree": "tourism",
        "cluster_max_zoom": 9,
        "max_label_zoom": 11,
        "icon_root": "wd-sdf-tourism",
    },
    "utilities": {
        "category_tree": "utilities",
        "cluster_max_zoom": 11,
        "max_label_zoom": 13,
        "icon_root": "wd-sdf-utilities",
    },
}

#: A passive basemap presence grammar bound per family (D5 — the
#: `wd-basemap-<family>-` always-replace namespace).
PRESENCE_TEMPLATE: dict[str, Any] = {
    "version": 8,
    "name": "{{layer.family}} presence",
    "sources": {
        "wd-basemap-{{layer.family}}": {
            "type": "vector",
            "tiles": [
                (
                    "{{env:MARTIN_TILE_URL}}/geoplaces/{z}/{x}/{y}.mlt"
                    "?category_tree={{layer.family}}&cache_ttl_days=1"
                )
            ],
            "encoding": "mlt",
            "minzoom": "{{layer.min_zoom}}",
            "maxzoom": 14,
        }
    },
    "sprite": [
        {
            "id": "wd-sdf-{{layer.family}}",
            "url": "{{env:MARTIN_TILE_URL}}/sdf_sprite/{{layer.sprite_collection}}",
        }
    ],
    "layers": [
        {
            "id": "wd-basemap-{{layer.family}}-icons",
            "type": "symbol",
            "source": "wd-basemap-{{layer.family}}",
            "source-layer": "geoplaces",
            "layout": {
                "icon-image": "wd-sdf-{{layer.family}}:mono/amenity.{{layer.family}}",
                "icon-allow-overlap": True,
                "icon-ignore-placement": True,
            },
        },
        {
            "id": "wd-basemap-{{layer.family}}-labels",
            "type": "symbol",
            "source": "wd-basemap-{{layer.family}}",
            "source-layer": "geoplaces",
            "minzoom": "{{layer.label_min_zoom}}",
            "layout": {"text-field": ["get", "name"]},
        },
    ],
}

PRESENCE_SCHEMA: dict[str, dict[str, Any]] = {
    "family": {"type": "string"},
    "sprite_collection": {"type": "string"},
    "label_min_zoom": {"type": "number", "min": 0, "max": 22},
}

#: A plain inline basemap document (the composed host).
BASEMAP: dict[str, Any] = {
    "version": 8,
    "name": "test base",
    "sources": {},
    "layers": [
        {"id": "place_point_label_rank_2", "type": "symbol", "layout": {}},
        {"id": "road", "type": "line", "paint": {}},
    ],
}

_TEMPLATE_IDS = itertools.count(1)


def _make_template(
    document: dict[str, Any] | None = None,
    schema: dict[str, Any] | None = None,
    **overrides: Any,
) -> MapStyleTemplate:
    fields: dict[str, Any] = {
        "slug": f"test-template-{next(_TEMPLATE_IDS)}",
        "profile": "full",
        "version": TEMPLATE_VERSION,
        "document": deepcopy(TEMPLATE if document is None else document),
        "bindings_schema": deepcopy(SCHEMA if schema is None else schema),
    }
    fields.update(overrides)
    return MapStyleTemplate.objects.create(**fields)


def _bound_row(
    template: MapStyleTemplate,
    slug: str,
    bindings: dict[str, Any] | None = None,
    **overrides: Any,
) -> MapLayer:
    fields: dict[str, Any] = {
        "slug": slug,
        "spec": "medium",
        "profile": template.profile,
        "role": MapLayer.Role.overlay,
        "min_zoom": 5.0,
        "max_zoom": None,
        "style_template": template,
        "style_bindings": deepcopy(GROUPS.get(slug, {}))
        if bindings is None
        else bindings,
    }
    fields.update(overrides)
    return MapLayer.objects.create(**fields)


def _inline_row(
    slug: str, document: dict[str, Any] | None = None, **fields: Any
) -> MapLayer:
    base: dict[str, Any] = {
        "slug": slug,
        "spec": "medium",
        "profile": "full",
        "role": MapLayer.Role.overlay,
        "style": deepcopy(TEMPLATE) if document is None else document,
        "version": TEMPLATE_VERSION,
    }
    base.update(fields)
    return MapLayer.objects.create(**base)


def _overlay_family() -> tuple[MapStyleTemplate, list[MapLayer]]:
    """One template bound by three groups — the shared-document case."""
    template = _make_template()
    rows = [_bound_row(template, slug) for slug in GROUPS]
    return template, rows


def _single(**template_fields: Any) -> tuple[MapStyleTemplate, MapLayer]:
    """A template bound by one row."""
    template = _make_template(**template_fields)
    return template, _bound_row(template, "restaurant")


def _get(client: Client, path: str) -> Any:
    response = client.get(path)
    assert response.status_code == 200, response.content
    return response


def _body(response: Any) -> dict[str, Any]:
    return json.loads(response.content)


def _entries(client: Client, query: str = "") -> dict[str, dict[str, Any]]:
    response = _get(client, f"/v1/map/layers{query}")
    return {entry["slug"]: entry for entry in response.json()["data"]}


def _served(client: Client, slug: str, query: str = "") -> Any:
    return _get(client, f"/v1/map/styles/{slug}.json?spec=medium{query}")


@pytest.fixture(autouse=True)
def _registry_and_cache() -> Iterator[None]:
    """A resolvable tile-origin row (the templates resolve
    ``{{env:MARTIN_TILE_URL}}`` through the registry) and fresh memos:
    catalog version, epoch, rendered bodies, bound-document memo and
    the serve-time guard's warning memo."""
    EnvVar.objects.all().delete()
    EnvVar.objects.create(name="MARTIN_TILE_URL", value=TILE_ORIGIN)
    cache.clear()
    api._gated_warned.clear()
    yield
    cache.clear()
    api._gated_warned.clear()


def _fresh_catalog() -> None:
    """Let the catalog version memo window (10 s) pass — and drop the
    ETag-keyed body cache.

    ``modified`` is written by a PostgreSQL trigger with ``now()`` — the
    TRANSACTION timestamp, constant inside a test's transaction — so an
    ORM edit inside one test cannot rely on ``max(modified)`` moving the
    catalog version (autocommit statements each get their own). The
    cache clear forces the re-render a deploy would see."""
    cache.clear()


def _break(slug: str, bindings: dict[str, Any] | None) -> None:
    """A binding edit that escaped the gates (an ORM write bypasses
    ``clean()``) — the state the serve-time guard exists for."""
    MapLayer.objects.filter(slug=slug).update(style_bindings=bindings)
    cache.clear()


def _prime_memo(layer: MapLayer, document: dict[str, Any]) -> None:
    """Store ``document`` under the row's bound-document memo key — the
    state a memo written before a binder fix leaves behind (SF1's second
    net exists for exactly this)."""
    cache.set(binding.bound_document_cache_key(layer), document, timeout=60)


# ── The effective document ─────────────────────────────────────────────


@pytest.mark.django_db
class TestBoundDocumentIsServed:
    def test_style_endpoint_serves_the_bound_document_complete(self) -> None:
        _overlay_family()
        body = _body(_served(Client(), "restaurant"))
        source = body["sources"]["wd-restaurant"]
        assert source["minzoom"] == 5  # an integer although the column is a float
        assert "maxzoom" not in source  # the NULL built-in removes the node
        assert "category_tree=restaurant" in source["tiles"][0]
        assert "&cluster_max_zoom=7" in source["tiles"][0]
        assert "&max_label_zoom=11" in source["tiles"][0]
        # the "" default renders inline; the tile version the injector
        # appends (a registered Martin source) follows
        assert re.search(r"&cache_ttl_days=1(&v=[0-9a-f]+)?$", source["tiles"][0])
        assert source["tiles"][0].startswith(TILE_ORIGIN)
        assert body["sprite"] == [
            {"id": "wd-sdf-restaurant", "url": f"{TILE_ORIGIN}/sdf_sprite/restaurant"}
        ]
        layer = body["layers"][0]
        assert layer["id"] == "wd-restaurant"
        assert layer["filter"] == ["==", ["get", "count"], 1]  # the json default
        assert (
            layer["layout"]["icon-image"] == "wd-sdf-restaurant:mono/amenity.restaurant"
        )
        assert "icon-overlap" not in layer["layout"]  # null default removes
        assert layer["paint"]["icon-opacity"] == ["step", ["zoom"], 0, 11, 1]
        assert body["metadata"]["wd:slot_layers"] == ["wd-restaurant"]
        assert body["metadata"]["wd:slug"] == "restaurant"
        assert "{{layer." not in json.dumps(body)
        assert "{{env:" not in json.dumps(body)

    def test_each_group_carries_its_own_bindings(self) -> None:
        _overlay_family()
        client = Client()
        tourism = _body(_served(client, "tourism"))
        utilities = _body(_served(client, "utilities"))
        assert "&cluster_max_zoom=9" in tourism["sources"]["wd-tourism"]["tiles"][0]
        assert (
            "&cluster_max_zoom=11" in utilities["sources"]["wd-utilities"]["tiles"][0]
        )
        assert set(tourism["sources"]) == {"wd-tourism"}
        assert set(utilities["sources"]) == {"wd-utilities"}

    def test_tokenized_mode_keeps_parameter_tokens_and_no_binding_token(self) -> None:
        template = _make_template()
        row = _bound_row(template, "restaurant")
        scale = MapParameter.objects.create(
            slug="poi.icon_scale",
            kind="number",
            default=1,
            constraints={"min": 0.5, "max": 2},
        )
        MapLayerParameter.objects.create(layer=row, parameter=scale)
        client = Client()
        tokenized = _body(_served(client, "restaurant", "&mode=tokenized"))
        assert tokenized["layers"][0]["layout"]["icon-size"] == "{{poi.icon_scale}}"
        assert "{{layer." not in json.dumps(tokenized)
        assert "{{env:" not in json.dumps(tokenized)  # secrets resolve in both modes
        assert set(tokenized["sources"]) == {"wd-restaurant"}
        resolved = _body(_served(client, "restaurant"))
        assert resolved["layers"][0]["layout"]["icon-size"] == 1

    def test_wd_version_is_the_later_of_row_and_template(self) -> None:
        template, row = _single()
        served = _body(_served(Client(), "restaurant"))["metadata"]["wd:version"]
        assert served == max(row.modified, template.modified).isoformat()
        # the rule itself, on in-memory rows (``modified`` is trigger-written
        # in the database — the transaction clock, constant in a test)
        earlier = datetime(2026, 1, 1, tzinfo=timezone.utc)
        later = earlier + timedelta(hours=1)
        bound = MapLayer(
            slug="x",
            spec="medium",
            style_template=MapStyleTemplate(slug="t", modified=later, document={}),
            modified=earlier,
        )
        inline = MapLayer(
            slug="y", spec="medium", style={"version": 8}, modified=earlier
        )
        assert api._inject_serving_metadata({}, bound)["metadata"]["wd:version"] == (
            later.isoformat()
        )
        assert api._inject_serving_metadata({}, inline)["metadata"]["wd:version"] == (
            earlier.isoformat()
        )

    def test_a_bound_row_is_indistinguishable_from_an_inline_twin(self) -> None:
        """The URL, the document shape and the layer/source/sprite ids are
        those of an equivalent inline document (map-style-api)."""
        template = _make_template()
        bound = _bound_row(template, "restaurant", min_zoom=5.0, max_zoom=14.0)
        document = binding.bind_style(
            template.document, binding.effective_binding_values(bound)
        )
        _inline_row("inline-twin", document, min_zoom=5.0, max_zoom=14.0)
        client = Client()
        bound_body = _body(_served(client, "restaurant"))
        inline_body = _body(_served(client, "inline-twin"))
        for body in (bound_body, inline_body):
            body["metadata"].pop("wd:slug")
            body["metadata"].pop("wd:version")  # the rows' own modified
        assert bound_body == inline_body

    def test_the_effective_document_is_produced_once_per_request(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Review SF4: every production of the effective document is a
        memo read plus a leftover-token walk of the whole document, so a
        request produces it once and passes that copy around — the style
        endpoint's guard, body and version token read one production per
        request; a catalog entry's version token and style URL read one
        production per entry (next to the catalog's own guard pass)."""
        produced: list[int] = []
        real = api._produced_document

        def counting(layer: MapLayer) -> tuple[dict[str, Any] | None, str | None]:
            assert layer.pk is not None
            produced.append(layer.pk)
            return real(layer)

        monkeypatch.setattr(api, "_produced_document", counting)
        _template, rows = _overlay_family()
        restaurant = rows[0]
        assert restaurant.pk is not None
        client = Client()
        assert _served(client, "restaurant").status_code == 200
        assert produced == [restaurant.pk]
        produced.clear()
        _entries(client)
        # the catalog's guard pass (``_servable``) plus ONE production per
        # entry, shared by the version token and the style URL
        assert {pk: produced.count(pk) for pk in set(produced)} == {
            row.pk: 2 for row in rows
        }


# ── The catalog payload ────────────────────────────────────────────────


@pytest.mark.django_db
class TestCatalogPayload:
    def test_entry_reports_the_template_rules_version_and_no_bindings(self) -> None:
        template, rows = _overlay_family()
        assert all(row.version == "" for row in rows)
        entry = _entries(Client())["restaurant"]
        assert entry["version"] == TEMPLATE_VERSION  # the template's
        assert (
            entry["style_version"]
            and f"v={entry['style_version']}" in entry["style_url"]
        )
        dumped = json.dumps(entry)
        assert "style_bindings" not in dumped
        assert "bindings" not in dumped
        for key in SCHEMA:  # no binding value under any key
            assert f'"{key}"' not in dumped

    def test_detail_and_martin_parity_carry_the_same_token(self) -> None:
        _overlay_family()
        client = Client()
        listed = _entries(client)["restaurant"]
        detail = _body(_get(client, "/v1/map/layers/restaurant"))
        assert detail["style_version"] == listed["style_version"]
        catalog = _body(_get(client, "/v1/map/catalog"))["styles"]
        assert catalog["restaurant"]["path"] == listed["style_url"]

    def test_spec_variants_bind_the_same_template_row(self) -> None:
        """Templates have no device-tier dimension: a high variant of the
        same slug binds the same template with its own bindings."""
        template, row = _single()
        MapLayer.objects.create(
            slug="restaurant",
            spec="high",
            profile="full",
            role="overlay",
            min_zoom=5.0,
            style_template=template,
            style_bindings={**GROUPS["restaurant"], "cluster_max_zoom": 6},
        )
        body = _body(_served(Client(), "restaurant", "&spec=high"))
        assert "&cluster_max_zoom=6" in body["sources"]["wd-restaurant"]["tiles"][0]
        assert (
            "&cluster_max_zoom=7"
            in _body(_served(Client(), "restaurant"))["sources"]["wd-restaurant"][
                "tiles"
            ][0]
        )


# ── Tokens, cache keys, ETags ──────────────────────────────────────────


@pytest.mark.django_db
class TestTokenAndCacheRotation:
    @pytest.fixture(autouse=True)
    def _fresh_memo(self) -> Iterator[None]:
        _fresh_catalog()
        yield
        _fresh_catalog()

    def test_immutable_stamp_only_on_a_matching_token(self) -> None:
        _overlay_family()
        client = Client()
        entry = _entries(client)["restaurant"]
        token = entry["style_version"]
        matched = _served(client, "restaurant", f"&v={token}")
        assert "immutable" in matched.headers["Cache-Control"]
        assert matched.headers["X-Map-Style-Version"] == token
        stale = _served(client, "restaurant", "&v=000000000000")
        assert "immutable" not in stale.headers["Cache-Control"]
        assert stale.headers["X-Map-Style-Version"] == token
        assert stale.json() == matched.json()  # current content either way
        unversioned = _served(client, "restaurant")
        assert "immutable" not in unversioned.headers["Cache-Control"]

    def test_template_edit_rotates_every_bound_layer_and_the_catalog(self) -> None:
        template, rows = _overlay_family()
        client = Client()
        before = _entries(client)
        tokens = {slug: entry["style_version"] for slug, entry in before.items()}
        etags = {
            slug: client.get(f"/v1/map/layers/{slug}").headers["ETag"]
            for slug in before
        }
        catalog_etag = client.get("/v1/map/layers").headers["ETag"]
        bodies = {slug: _served(client, slug).content for slug in before}
        row_modified = {row.pk: row.modified for row in rows}

        template.document["layers"][0]["paint"]["text-opacity"] = 0.5
        template.save()
        _fresh_catalog()

        after = _entries(client)
        for slug, entry in after.items():
            assert entry["style_version"] != tokens[slug]
            assert f"v={entry['style_version']}" in entry["style_url"]
        for row in rows:  # the rows are untouched
            row.refresh_from_db()
            assert row.modified == row_modified[row.pk]
        # the previous rendered bodies are unreachable by cache key: the old
        # URL answers with the NEW body under the bounded-staleness policy
        old_url = _served(client, "restaurant", f"&v={tokens['restaurant']}")
        assert "immutable" not in old_url.headers["Cache-Control"]
        assert old_url.content != bodies["restaurant"]
        assert _body(old_url)["layers"][0]["paint"]["text-opacity"] == 0.5
        assert _served(client, "restaurant").content == old_url.content
        assert (
            after["restaurant"]["style_version"]
            in _served(client, "restaurant").headers["X-Map-Style-Version"]
        )
        # detail ETags and the catalog ETag follow
        for slug in before:
            assert client.get(f"/v1/map/layers/{slug}").headers["ETag"] != etags[slug]
        assert client.get("/v1/map/layers").headers["ETag"] != catalog_etag

    def test_binding_edit_rotates_only_that_layer(self) -> None:
        _overlay_family()
        client = Client()
        before = _entries(client)
        detail_before = {
            slug: client.get(f"/v1/map/layers/{slug}").headers["ETag"]
            for slug in before
        }
        restaurant = MapLayer.objects.get(slug="restaurant")
        restaurant.style_bindings = {
            **(restaurant.style_bindings or {}),
            "cluster_max_zoom": 8,
        }
        restaurant.save(update_fields=["style_bindings"])
        _fresh_catalog()
        after = _entries(client)
        assert (
            after["restaurant"]["style_version"]
            != before["restaurant"]["style_version"]
        )
        for other in ("tourism", "utilities"):
            assert after[other]["style_version"] == before[other]["style_version"]
            assert _served(client, other).content  # still served
            assert (
                client.get(f"/v1/map/layers/{other}").headers["ETag"]
                == detail_before[other]
            )
        assert (
            client.get("/v1/map/layers/restaurant").headers["ETag"]
            != detail_before["restaurant"]
        )
        assert (
            "&cluster_max_zoom=8"
            in _body(_served(client, "restaurant"))["sources"]["wd-restaurant"][
                "tiles"
            ][0]
        )
        assert (
            "&cluster_max_zoom=9"
            in _body(_served(client, "tourism"))["sources"]["wd-tourism"]["tiles"][0]
        )

    def test_builtin_change_rotates_token_and_body(self) -> None:
        """``min_zoom`` is a built-in read from the row: the bound document
        follows without any template or binding edit (spec scenario
        "Built-ins follow the row")."""
        template, row = _single()
        client = Client()
        before = _entries(client)["restaurant"]
        row.min_zoom = 4.0
        row.save(update_fields=["min_zoom"])
        _fresh_catalog()
        after = _entries(client)["restaurant"]
        assert after["style_version"] != before["style_version"]
        assert (
            _body(_served(client, "restaurant"))["sources"]["wd-restaurant"]["minzoom"]
            == 4
        )

    def test_schema_default_change_rotates_every_bound_layer(self) -> None:
        """The binding values are digested AFTER the schema defaults: a
        changed default re-keys the token exactly like a changed binding."""
        template, rows = _overlay_family()
        client = Client()
        before = {
            slug: entry["style_version"] for slug, entry in _entries(client).items()
        }
        schema = deepcopy(template.binding_schema())
        schema["raw_filter"]["default"] = ["==", ["get", "count"], 2]
        template.bindings_schema = schema
        template.save()
        _fresh_catalog()
        for slug, entry in _entries(client).items():
            assert entry["style_version"] != before[slug]
        assert _body(_served(client, "restaurant"))["layers"][0]["filter"] == [
            "==",
            ["get", "count"],
            2,
        ]

    def test_style_cache_key_folds_the_binding_inputs(self) -> None:
        template, row = _single()
        key = api._style_cache_key(row, tokenized=False, digest="d", epoch="pinned")
        assert key.endswith(":d:pinned")  # the pre-template shape for the digest tail
        stamp = api._style_cache_key(row, tokenized=False, digest="d", epoch="pinned")
        template.document["layers"][0]["paint"]["text-opacity"] = 0.25
        template.save()
        row = MapLayer.objects.select_related("style_template").get(pk=row.pk)
        edited = api._style_cache_key(row, False, "d", "pinned")
        assert edited != stamp
        row.style_bindings = {**(row.style_bindings or {}), "max_label_zoom": 12}
        assert api._style_cache_key(row, False, "d", "pinned") != edited
        # inline rows keep the exact pre-template key
        inline = _inline_row("inline")
        assert api._style_cache_key(inline, False, "d", "pinned") == (
            f"basemaps:style:{inline.pk}:{inline.spec}:resolved:"
            f"{inline.modified.isoformat()}:d:pinned"
        )

    def test_catalog_version_follows_templates(self) -> None:
        client = Client()
        before = client.get("/v1/map/layers").headers["ETag"]
        template, _rows = _overlay_family()
        _fresh_catalog()
        created = client.get("/v1/map/layers").headers["ETag"]
        assert created != before
        template.name = "edited"
        template.save()
        _fresh_catalog()
        edited = client.get("/v1/map/layers").headers["ETag"]
        assert edited != created
        MapLayer.objects.filter(style_template=template).delete()
        template.delete()
        _fresh_catalog()
        assert client.get("/v1/map/layers").headers["ETag"] != edited

    @pytest.mark.parametrize(
        ("module", "name"),
        [
            pytest.param(binding, "BINDING_REVISION", id="binder-revision"),
            pytest.param(api, "STYLE_COMPOSITION_REVISION", id="composition-revision"),
        ],
    )
    def test_catalog_version_follows_the_code_revisions(
        self, module: Any, name: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Review SF3: a revision bump rotates the bound layers' tokens
        without touching a row — the catalog ETag must rotate with them,
        or a revalidating client (or edge) keeps the catalog that hands
        out the old ``?v=`` (immutable at the edge)."""
        _overlay_family()
        client = Client()
        _fresh_catalog()
        before = _get(client, "/v1/map/layers")
        tokens = {
            entry["slug"]: entry["style_version"] for entry in _body(before)["data"]
        }
        monkeypatch.setattr(module, name, getattr(module, name) + 1)
        _fresh_catalog()
        after = client.get("/v1/map/layers", HTTP_IF_NONE_MATCH=before.headers["ETag"])
        assert after.status_code == 200  # never a 304 for the old catalog
        assert after.headers["ETag"] != before.headers["ETag"]
        if name == "BINDING_REVISION":
            # … and the new body hands out the rotated tokens
            rotated = {
                entry["slug"]: entry["style_version"] for entry in _body(after)["data"]
            }
            assert set(rotated) == set(tokens) == set(GROUPS)
            assert all(rotated[slug] != tokens[slug] for slug in GROUPS)


# ── The serve-time guard ───────────────────────────────────────────────


def _guard_warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        record.getMessage()
        for record in caplog.records
        if record.name == API_LOGGER and record.levelno >= logging.WARNING
    ]


def _assert_gated(
    client: Client, slug: str, key: str, caplog: pytest.LogCaptureFixture
) -> str:
    """Absent from every catalog view, 404 on detail and style naming the
    key, and exactly one warning per layer naming the reason."""
    assert slug not in _entries(client)
    assert slug not in _body(_get(client, "/v1/map/catalog"))["styles"]
    assert client.get(f"/v1/map/layers/{slug}").status_code == 404
    detail = client.get(f"/v1/map/styles/{slug}.json?spec=medium")
    assert detail.status_code == 404
    payload = detail.json()
    assert payload["code"] == "not_found"
    assert key in payload["detail"] and slug in payload["detail"]
    assert (
        client.get(f"/v1/map/styles/{slug}.json?spec=medium&mode=tokenized").status_code
        == 404
    )
    warnings = _guard_warnings(caplog)
    assert len(warnings) == 1, warnings
    assert slug in warnings[0] and key in warnings[0]
    return payload["detail"]


def _null_inline() -> dict[str, Any]:
    """``null`` inline (``{{layer.icon_root}}:mono/…``) is a binder error."""
    return {**GROUPS["tourism"], "icon_root": None}


def _non_scalar_inline() -> dict[str, Any]:
    """An array bound where a scalar is needed inline."""
    return {**GROUPS["tourism"], "icon_root": ["a", "b"]}


def _null_in_step() -> dict[str, Any]:
    """``null`` inside the ``["step", …]`` expression of a paint property."""
    return {**GROUPS["tourism"], "max_label_zoom": None}


def _token_in_value() -> dict[str, Any]:
    """A binding VALUE carrying a binding token (review SF1) — what used
    to be inserted as-is and served verbatim."""
    return {**GROUPS["tourism"], "category_tree": "{{layer.slug}}"}


@pytest.mark.django_db
class TestServeTimeGuard:
    def test_leftover_token_is_not_served(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        _overlay_family()
        client = Client()
        assert "tourism" in _entries(client)  # served while bindable
        caplog.clear()
        # a binding lost behind the gates (ORM write, ``clean()`` bypassed)
        _break(
            "tourism",
            {k: v for k, v in GROUPS["tourism"].items() if k != "category_tree"},
        )
        with caplog.at_level(logging.WARNING, logger=API_LOGGER):
            detail = _assert_gated(client, "tourism", "category_tree", caplog)
        assert "cannot be produced" in detail
        # the other bound layers are unaffected
        assert "restaurant" in _entries(client)

    @pytest.mark.parametrize(
        ("breaker", "needle"),
        [
            pytest.param(_null_inline, "icon_root", id="null-inline"),
            pytest.param(_non_scalar_inline, "icon_root", id="non-scalar-inline"),
            pytest.param(
                _null_in_step, "max_label_zoom", id="null-in-a-step-expression"
            ),
            pytest.param(_token_in_value, "category_tree", id="token-in-a-value"),
        ],
    )
    def test_every_binder_error_class_gates_the_layer(
        self,
        breaker: Callable[[], dict[str, Any]],
        needle: str,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        _overlay_family()
        client = Client()
        _break("tourism", breaker())
        with caplog.at_level(logging.WARNING, logger=API_LOGGER):
            _assert_gated(client, "tourism", needle, caplog)

    def test_key_collision_gates_the_layer(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Two source keys that collide after binding (an authoring error
        the save gates reject) never reaches a client."""
        document = deepcopy(TEMPLATE)
        document["sources"]["wd-{{layer.icon_root}}"] = {"type": "geojson", "data": "x"}
        document["sources"]["wd-{{layer.category_tree}}"] = {
            "type": "geojson",
            "data": "y",
        }
        template = _make_template(document)
        _bound_row(
            template, "restaurant", {**GROUPS["restaurant"], "icon_root": "restaurant"}
        )
        client = Client()
        with caplog.at_level(logging.WARNING, logger=API_LOGGER):
            _assert_gated(client, "restaurant", "collision", caplog)

    @pytest.mark.parametrize(
        "lookalike",
        [
            pytest.param("{{layer.Slug}}", id="bad-key-grammar"),
            # review nit: the binder's "{{layer." fast path skipped this
            # one — it was served verbatim instead of gating the layer
            pytest.param("{{ layer.slug }}", id="stray-whitespace"),
        ],
    )
    def test_malformed_token_gates_the_layer(
        self, lookalike: str, caplog: pytest.LogCaptureFixture
    ) -> None:
        template, row = _single()
        MapStyleTemplate.objects.filter(pk=template.pk).update(
            document={**template.document, "name": lookalike}
        )
        cache.clear()  # the bound-document memo keys on the template digest
        client = Client()
        with caplog.at_level(logging.WARNING, logger=API_LOGGER):
            _assert_gated(client, "restaurant", "malformed", caplog)

    def test_one_warning_per_layer_and_reason(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        _overlay_family()
        _break("tourism", {})
        client = Client()
        with caplog.at_level(logging.WARNING, logger=API_LOGGER):
            for _ in range(3):
                client.get("/v1/map/layers")
                client.get("/v1/map/styles/tourism.json?spec=medium")
            assert len(_guard_warnings(caplog)) == 1
            # a registry edit resets the memo (the same contract as the env
            # gate) — the signal fires on the row, the catalog re-renders
            EnvVar.objects.create(name="ANOTHER_KEY", value="v")
            client.get("/v1/map/layers")
            assert len(_guard_warnings(caplog)) == 2

    def test_a_memoized_document_with_a_leftover_token_is_not_served(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Review SF1, second net: the binder rejects token-carrying values,
        but a bound document memoized before it did (or ANY produced
        document that still carries a ``{{layer.…}}`` token) is never
        served — gated like an unbindable one, naming the token."""
        template, row = _single()
        smuggled = binding.bind_style(
            template.document, binding.effective_binding_values(row)
        )
        assert "{{layer." not in json.dumps(smuggled)
        smuggled["name"] = "{{layer.slug}}"  # what a token-carrying value produced
        _prime_memo(row, smuggled)
        client = Client()
        with caplog.at_level(logging.WARNING, logger=API_LOGGER):
            detail = _assert_gated(client, "restaurant", "slug", caplog)
        assert "still carries binding token(s): {{layer.slug}}" in detail
        warnings = _guard_warnings(caplog)
        assert len(warnings) == 1
        assert "restaurant" in warnings[0] and "{{layer.slug}}" in warnings[0]

    def test_an_inline_style_carrying_a_binding_token_is_not_served(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """No binding token is ever served, whatever the source: an inline
        row written behind the save gate (which rejects the token) is
        gated the same way."""
        _inline_row(
            "inline-smuggled", deepcopy(TEMPLATE)
        )  # a template stored as a style
        client = Client()
        with caplog.at_level(logging.WARNING, logger=API_LOGGER):
            detail = _assert_gated(client, "inline-smuggled", "category_tree", caplog)
        assert "its style still carries binding token(s)" in detail
        assert "{{layer.category_tree}}" in detail

    def test_undeclared_stored_binding_keys_are_ignored_at_bind_time(self) -> None:
        """Rejected at save and seed — never at serve time."""
        template, row = _single()
        _break(
            "restaurant",
            {**GROUPS["restaurant"], "stale_key": "x", "slug": "hijack"},
        )
        body = _body(_served(Client(), "restaurant"))
        assert set(body["sources"]) == {"wd-restaurant"}  # the built-in won

    def test_a_presence_block_that_fails_to_bind_is_skipped(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        template = _make_template(
            deepcopy(PRESENCE_TEMPLATE), deepcopy(PRESENCE_SCHEMA), slug="poi-presence"
        )
        presence = MapLayer.objects.create(
            slug="restaurant-presence",
            spec="medium",
            profile="full",
            role=MapLayer.Role.presence,
            min_zoom=12.0,
            style_template=template,
            style_bindings={
                "family": "restaurant",
                "sprite_collection": "restaurant",
                "label_min_zoom": 15,
            },
        )
        basemap = MapLayer.objects.create(
            slug="base",
            spec="high",
            profile="full",
            role=MapLayer.Role.basemap,
            style=deepcopy(BASEMAP),
            version=TEMPLATE_VERSION,
        )
        basemap.presence_layers.set([presence])
        client = Client()
        served = _body(_served(client, "base", ""))
        # composed directly BELOW the keeper-label band: the block renders
        # under the keeper label, above everything beneath the band
        assert [layer["id"] for layer in served["layers"]] == [
            "wd-basemap-restaurant-icons",
            "wd-basemap-restaurant-labels",
            "place_point_label_rank_2",
            "road",
        ]
        assert served["sources"]["wd-basemap-restaurant"]["minzoom"] == 12

        _break("restaurant-presence", {"family": "restaurant"})
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger=API_LOGGER):
            served = _body(_served(client, "base", ""))
            warnings = _guard_warnings(caplog)
        assert [layer["id"] for layer in served["layers"]] == [
            "place_point_label_rank_2",
            "road",
        ]
        assert "wd-basemap-restaurant" not in served["sources"]
        assert len(warnings) == 1 and "restaurant-presence" in warnings[0]
        # the first missing key the binder meets (the step expression
        # comes before the sprite URL)
        assert "label_min_zoom" in warnings[0]

    def test_a_presence_block_memoized_with_a_leftover_token_is_skipped(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Review SF1: the second net reaches the composition too — a
        presence document that still carries a token is left out with a
        warning, and the basemap still serves."""
        template = _make_template(
            deepcopy(PRESENCE_TEMPLATE), deepcopy(PRESENCE_SCHEMA), slug="poi-presence"
        )
        presence = MapLayer.objects.create(
            slug="restaurant-presence",
            spec="medium",
            profile="full",
            role=MapLayer.Role.presence,
            min_zoom=12.0,
            style_template=template,
            style_bindings={
                "family": "restaurant",
                "sprite_collection": "restaurant",
                "label_min_zoom": 15,
            },
        )
        basemap = MapLayer.objects.create(
            slug="base",
            spec="high",
            profile="full",
            role=MapLayer.Role.basemap,
            style=deepcopy(BASEMAP),
            version=TEMPLATE_VERSION,
        )
        basemap.presence_layers.set([presence])
        smuggled = binding.bind_style(
            template.document, binding.effective_binding_values(presence)
        )
        smuggled["name"] = "{{layer.family}}"
        _prime_memo(presence, smuggled)
        client = Client()
        with caplog.at_level(logging.WARNING, logger=API_LOGGER):
            served = _body(_served(client, "base", ""))
            warnings = _guard_warnings(caplog)
        assert [layer["id"] for layer in served["layers"]] == [
            "place_point_label_rank_2",
            "road",
        ]
        assert "wd-basemap-restaurant" not in served["sources"]
        assert len(warnings) == 1 and "restaurant-presence" in warnings[0]
        assert "still carries binding token(s): {{layer.family}}" in warnings[0]

    def test_an_inline_presence_block_with_a_leftover_token_is_skipped_with_a_warning(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Review round 3, nit 2: an INLINE presence row that cannot be
        served — here a template stored as a style, written behind the save
        gate — is left out of the composition like an unbindable bound one,
        and warns the same once (it used to vanish silently)."""
        _inline_row("restaurant-presence", role=MapLayer.Role.presence, min_zoom=12.0)
        basemap = MapLayer.objects.create(
            slug="base",
            spec="high",
            profile="full",
            role=MapLayer.Role.basemap,
            style=deepcopy(BASEMAP),
            version=TEMPLATE_VERSION,
        )
        basemap.presence_layers.set([MapLayer.objects.get(slug="restaurant-presence")])
        client = Client()
        api._gated_warned.clear()
        caplog.clear()
        served: dict[str, Any] = {}
        with caplog.at_level(logging.WARNING, logger=API_LOGGER):
            for _ in range(2):  # the basemap still serves, twice
                served = _body(_served(client, "base", ""))
            warnings = _guard_warnings(caplog)
        assert [layer["id"] for layer in served["layers"]] == [
            "place_point_label_rank_2",
            "road",
        ]
        assert "{{layer." not in json.dumps(served)
        assert len(warnings) == 1, warnings
        assert "restaurant-presence" in warnings[0]
        assert "still carries binding token(s)" in warnings[0]

    def test_presence_template_edit_rotates_the_composed_basemaps(self) -> None:
        template = _make_template(
            deepcopy(PRESENCE_TEMPLATE), deepcopy(PRESENCE_SCHEMA), slug="poi-presence"
        )
        presence = MapLayer.objects.create(
            slug="restaurant-presence",
            spec="medium",
            profile="full",
            role=MapLayer.Role.presence,
            min_zoom=12.0,
            style_template=template,
            style_bindings={
                "family": "restaurant",
                "sprite_collection": "restaurant",
                "label_min_zoom": 15,
            },
        )
        basemap = MapLayer.objects.create(
            slug="base",
            spec="high",
            profile="full",
            role=MapLayer.Role.basemap,
            style=deepcopy(BASEMAP),
            version=TEMPLATE_VERSION,
        )
        basemap.presence_layers.set([presence])
        client = Client()
        before = _entries(client)["base"]
        detail_etag = client.get("/v1/map/layers/base").headers["ETag"]
        body_before = _served(client, "base", "").content

        template.document["layers"][1]["layout"]["text-size"] = 12
        template.save()
        _fresh_catalog()
        after = _entries(client)["base"]
        assert after["style_version"] != before["style_version"]
        assert client.get("/v1/map/layers/base").headers["ETag"] != detail_etag
        assert _served(client, "base", "").content != body_before

        # a binding edit on the presence row rotates the composed basemap too
        presence.style_bindings = {
            "family": "restaurant",
            "sprite_collection": "restaurant",
            "label_min_zoom": 16,
        }
        presence.save()
        _fresh_catalog()
        assert _entries(client)["base"]["style_version"] != after["style_version"]
        assert _body(_served(client, "base", ""))["layers"][1]["minzoom"] == 16


# ── Watcher and verifier probes ────────────────────────────────────────


@pytest.mark.django_db
class TestAssetProbes:
    def test_watcher_probes_bound_sprite_packs(self) -> None:
        _overlay_family()
        styles = tile_assets._active_authored_styles()
        assert len(styles) == 3  # no row carries an inline style
        sprites, fonts, _terrain = tile_assets.collect_martin_probes()
        assert f"{TILE_ORIGIN}/sdf_sprite/restaurant.json" in sprites
        assert f"{TILE_ORIGIN}/sdf_sprite/restaurant.png" in sprites
        assert f"{TILE_ORIGIN}/sdf_sprite/utilities.json" in sprites
        assert f"{TILE_ORIGIN}/font/Noto%20Sans%20Regular/0-255" in fonts

    def test_a_row_that_cannot_bind_is_skipped_by_the_watcher(self) -> None:
        _overlay_family()
        MapLayer.objects.filter(slug="tourism").update(style_bindings={})
        assert len(tile_assets._active_authored_styles()) == 2

    def test_the_probe_collectors_warn_once_per_row_and_reason(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Review round 3, nit 5: the watcher and the verifier run on a
        schedule — a skipped row is logged ONCE per collector and reason,
        not on every run; a row that serves again is forgotten, and its
        next failure warns afresh."""
        tile_assets._probe_skipped_warned.clear()
        _overlay_family()
        tourism = MapLayer.objects.get(slug="tourism")
        skipped = tile_assets._probe_skipped_warned
        logger_name = "server.apps.basemaps"

        def warnings() -> list[tuple[Any, Any, Any]]:
            """(context, layer, reason) of every probe warning so far."""
            found: list[tuple[Any, Any, Any]] = []
            for record in caplog.records:
                if record.name != logger_name or record.levelno < logging.WARNING:
                    continue
                if "style-probe-skipped" not in record.getMessage():
                    continue
                # structlog hands the whole event dict to stdlib logging
                event: dict[str, Any] = (
                    record.msg if isinstance(record.msg, dict) else {}
                )
                found.append(
                    (
                        event.get("context"),
                        event.get("layer"),
                        event.get("reason"),
                    )
                )
            return found

        caplog.clear()
        with caplog.at_level(logging.WARNING, logger=logger_name):
            MapLayer.objects.filter(pk=tourism.pk).update(style_bindings={})
            for _ in range(3):  # three scheduled watcher runs
                assert len(tile_assets._active_authored_styles()) == 2
            assert warnings() == [("martin-watch", "tourism", warnings()[0][2])]
            assert "has no value" in (warnings()[0][2] or "")
            assert (
                tile_assets._external_referenced({"https://tiles.example.org/pack"})
                == set()
            )
            tile_assets._external_referenced({"https://tiles.example.org/pack"})
            # the verifier is its own collector: one warning of its own
            assert [context for context, _layer, _reason in warnings()] == [
                "martin-watch",
                "external-verifier",
            ]
            # the row serves again → forgotten (nothing stale is kept) …
            MapLayer.objects.filter(pk=tourism.pk).update(
                style_bindings=GROUPS["tourism"]
            )
            assert len(tile_assets._active_authored_styles()) == 3
            assert (
                tile_assets._external_referenced({"https://tiles.example.org/pack"})
                == set()
            )
            assert skipped == set()
            # … and its next failure — another reason — warns afresh
            MapLayer.objects.filter(pk=tourism.pk).update(
                style_bindings={**GROUPS["tourism"], "icon_root": None}
            )
            assert len(tile_assets._active_authored_styles()) == 2
            assert (
                len([entry for entry in warnings() if entry[0] == "martin-watch"]) == 2
            )

    def test_a_verifier_url_from_a_document_with_a_leftover_token_is_not_referenced(
        self,
    ) -> None:
        """Review SF1: the probe collectors skip a produced document that
        still carries a binding token (never served, so never probed)."""
        external = "https://tiles.example.org/smuggled-pack"
        document = deepcopy(TEMPLATE)
        document["sprite"].append({"id": "ext", "url": external})
        template = _make_template(document, styl_ignored_rules=["*"])
        row = _bound_row(template, "restaurant")
        smuggled = binding.bind_style(
            template.document, binding.effective_binding_values(row)
        )
        smuggled["name"] = "{{layer.slug}}"
        _prime_memo(row, smuggled)
        assert tile_assets._active_authored_styles() == []
        assert tile_assets._external_referenced({external}) == set()

    def test_verifier_sees_a_url_that_exists_only_in_a_template(self) -> None:
        external = "https://tiles.example.org/external-pack"
        document = deepcopy(TEMPLATE)
        document["sprite"].append({"id": "ext", "url": f"{external}"})
        template = _make_template(document, styl_ignored_rules=["*"])
        _bound_row(template, "restaurant")
        referenced = tile_assets._external_referenced(
            {external, "https://other.example.org"}
        )
        assert referenced == {external}
