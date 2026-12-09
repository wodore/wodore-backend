"""Admin, live editor and detach for style templates (openspec
``map-style-templates``, design D11).

* ``MapStyleTemplateAdmin`` — registered with an Unfold tab; the change
  form lists the bound layers, offers the template/schema editors and
  the "Preview as" picker (one shared editor JS, configured by mode);
  deleting a referenced template is refused with a readable error;
* ``MapLayerAdmin`` — bound rows get the bindings editor, the bound
  document read-only and the serving URL; no inline style editor; the
  add form offers the three-way style source; **Detach from template**
  (change-form view and changelist action) keeps the served document;
* ``preview_live`` — the template shape (bind for the subject → lint the
  BOUND document, findings by path → resolve → compose; defaults-only
  without a subject; panel overrides win, preview-only) and the bound
  shape (edited bindings), each behind its change permission.
"""

from __future__ import annotations

import io
import itertools
import json
import re
from collections.abc import Iterator
from copy import deepcopy
from html import unescape
from typing import Any

import pytest

from django.contrib import admin
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.management import call_command
from django.test import Client
from django.urls import reverse

from server.apps.basemaps import binding
from server.apps.basemaps.admin import (
    MapLayerAdmin,
    MapStyleTemplateAdmin,
    detach_layer,
)
from server.apps.basemaps.models import (
    MapLayer,
    MapLayerParameter,
    MapParameter,
    MapStyleTemplate,
)
from server.apps.envvars.models import EnvVar

TEMPLATE_VERSION = "26.4.4"
TILE_ORIGIN = "https://tiles.test"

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
                    "&cache_ttl_days=1"
                )
            ],
            "encoding": "mlt",
            "minzoom": "{{layer.min_zoom}}",
            "maxzoom": 14,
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
                "icon-overlap": "{{layer.icon_overlap}}",
                "text-field": ["get", "name"],
                "text-font": ["Noto Sans Regular"],
                "text-halo-width": ["step", ["zoom"], 1.2, 14, 1.6],
            },
            "paint": {"text-halo-color": "#ffffff", "text-opacity": 1},
        }
    ],
    "metadata": {"wd:slot_layers": ["wd-{{layer.slug}}"]},
}

SCHEMA: dict[str, dict[str, Any]] = {
    "category_tree": {"type": "string", "description": "the group's category tree"},
    "cluster_max_zoom": {"type": "number", "min": 0, "max": 18},
    "raw_filter": {"type": "json", "default": ["==", ["get", "count"], 1]},
    "icon_root": {"type": "string", "default": "mono"},
    "icon_overlap": {"type": "string", "default": None},
}

GROUPS: dict[str, dict[str, Any]] = {
    "restaurant": {"category_tree": "restaurant", "cluster_max_zoom": 7},
    "tourism": {"category_tree": "tourism", "cluster_max_zoom": 9},
}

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
_INLINE_MANAGEMENT = {
    "layer_parameters-TOTAL_FORMS": "0",
    "layer_parameters-INITIAL_FORMS": "0",
    "layer_parameters-MIN_NUM_FORMS": "0",
    "layer_categories-TOTAL_FORMS": "0",
    "layer_categories-INITIAL_FORMS": "0",
    "layer_categories-MIN_NUM_FORMS": "0",
    "layer_attributions-TOTAL_FORMS": "0",
    "layer_attributions-INITIAL_FORMS": "0",
    "layer_attributions-MIN_NUM_FORMS": "0",
}


def _bound_layers_management(template: MapStyleTemplate) -> dict[str, str]:
    """The read-only Bound-layers inline's management form and its existing
    rows (only the pk and the parent link are posted — every column is
    readonly)."""
    bound = list(template.bound_layers.order_by("role", "order", "slug"))
    data: dict[str, str] = {
        "bound_layers-TOTAL_FORMS": str(len(bound)),
        "bound_layers-INITIAL_FORMS": str(len(bound)),
        "bound_layers-MIN_NUM_FORMS": "0",
        "bound_layers-MAX_NUM_FORMS": "0",
    }
    for index, layer in enumerate(bound):
        data[f"bound_layers-{index}-id"] = str(layer.pk)
        data[f"bound_layers-{index}-style_template"] = str(template.pk)
    return data


def _make_template(**overrides: Any) -> MapStyleTemplate:
    fields: dict[str, Any] = {
        "slug": f"poi-{next(_TEMPLATE_IDS)}",
        "profile": "full",
        "version": TEMPLATE_VERSION,
        "document": deepcopy(TEMPLATE),
        "bindings_schema": deepcopy(SCHEMA),
        "styl_ignored_rules": ["E022"],
    }
    fields.update(overrides)
    return MapStyleTemplate.objects.create(**fields)


def _template_post_data(
    template: MapStyleTemplate,
    document: dict[str, Any],
    schema: dict[str, Any] | None = None,
) -> dict[str, str]:
    """The template change form as the curator posts it (both JSON editors
    round-trip through their hidden textareas)."""
    return {
        **_bound_layers_management(template),
        "slug": template.slug,
        "profile": "full",
        "name": "POI",
        "description": "",
        "version": TEMPLATE_VERSION,
        "styl_ignored_rules": json.dumps(template.styl_ignored_rules or []),
        "document": json.dumps(document),
        "bindings_schema": json.dumps(
            template.bindings_schema if schema is None else schema
        ),
    }


def _messages(response: Any) -> list[str]:
    return [str(m) for m in response.context["messages"]]


def _bound_row(template: MapStyleTemplate, slug: str, **overrides: Any) -> MapLayer:
    fields: dict[str, Any] = {
        "slug": slug,
        "spec": "medium",
        "profile": template.profile,
        "role": MapLayer.Role.overlay,
        "min_zoom": 5.0,
        "style_template": template,
        "style_bindings": deepcopy(GROUPS.get(slug, GROUPS["restaurant"])),
    }
    fields.update(overrides)
    return MapLayer.objects.create(**fields)


def _inline_row(slug: str, **overrides: Any) -> MapLayer:
    fields: dict[str, Any] = {
        "slug": slug,
        "spec": "medium",
        "profile": "full",
        "role": MapLayer.Role.overlay,
        "style": {"version": 8, "sources": {}, "layers": []},
        "version": TEMPLATE_VERSION,
    }
    fields.update(overrides)
    return MapLayer.objects.create(**fields)


def _basemap() -> MapLayer:
    return MapLayer.objects.create(
        slug="test-base",
        spec="high",
        profile="full",
        role=MapLayer.Role.basemap,
        style=deepcopy(BASEMAP),
        version=TEMPLATE_VERSION,
    )


def _family() -> tuple[MapStyleTemplate, dict[str, MapLayer]]:
    template = _make_template()
    return template, {slug: _bound_row(template, slug) for slug in GROUPS}


def _layer_admin() -> MapLayerAdmin:
    registered = admin.site._registry[MapLayer]
    assert isinstance(registered, MapLayerAdmin)
    return registered


def _template_admin() -> MapStyleTemplateAdmin:
    registered = admin.site._registry[MapStyleTemplate]
    assert isinstance(registered, MapStyleTemplateAdmin)
    return registered


def _permissions(codenames: list[str]) -> list[Any]:
    """The basemaps app's permission rows for ``codenames``."""
    from django.contrib.auth.models import Permission

    return list(
        Permission.objects.filter(
            content_type__app_label="basemaps", codename__in=codenames
        )
    )


def _actions_for(user: Any) -> set[str]:
    """The changelist actions MapLayerAdmin offers ``user`` (re-read, so
    permissions granted since are not hidden by Django's per-instance
    permission cache)."""
    from django.test import RequestFactory

    request = RequestFactory().get(reverse("admin:basemaps_maplayer_changelist"))
    request.user = get_user_model().objects.get(pk=user.pk)
    return set(_layer_admin().get_actions(request))


def _field_names(fieldsets: Any) -> set[str]:
    return {
        name
        for _label, options in fieldsets
        for name in options["fields"]
        if isinstance(name, str)
    }


def _change_url(obj: Any) -> str:
    return reverse(
        f"admin:{obj._meta.app_label}_{obj._meta.model_name}_change", args=[obj.pk]
    )


def _post(client: Client, url: str, payload: dict[str, Any]) -> Any:
    response = client.post(url, json.dumps(payload), content_type="application/json")
    return response


def _served(client: Client, slug: str) -> dict[str, Any]:
    response = client.get(f"/v1/map/styles/{slug}.json?spec=medium")
    assert response.status_code == 200, response.content
    body: dict[str, Any] = response.json()
    body["metadata"].pop("wd:version")  # the row's own modified
    return body


@pytest.fixture(autouse=True)
def _registry_and_cache() -> Iterator[None]:
    EnvVar.objects.all().delete()
    EnvVar.objects.create(name="MARTIN_TILE_URL", value=TILE_ORIGIN)
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def superuser(db: None) -> Any:
    return get_user_model().objects.create_superuser(  # type: ignore  # custom manager inference gap
        email="admin@test.local", password="x"
    )


@pytest.fixture
def staff(db: None) -> Any:
    return get_user_model().objects.create_user(  # type: ignore  # custom manager inference gap
        email="staff@test.local", password="x", is_staff=True
    )


@pytest.fixture
def client(superuser: Any) -> Client:
    client = Client()
    client.force_login(superuser)
    return client


# ── Registration and change forms ──────────────────────────────────────


@pytest.mark.django_db
class TestChangeForms:
    def test_template_admin_is_registered_with_its_tab(self, client: Client) -> None:
        response = client.get("/admin/")
        assert response.status_code == 200
        assert (
            reverse("admin:basemaps_mapstyletemplate_changelist")
            in response.content.decode()
        )
        listing = client.get(reverse("admin:basemaps_mapstyletemplate_changelist"))
        assert listing.status_code == 200

    def test_template_change_form_lists_bound_layers_and_the_picker(
        self, client: Client
    ) -> None:
        template, rows = _family()
        response = client.get(_change_url(template))
        assert response.status_code == 200
        html = response.content.decode()
        for row in rows.values():
            assert _change_url(row) in html  # the read-only list links them
        assert 'id="wd-subject-select"' in html
        assert f'<option value="{rows["restaurant"].pk}"' in html
        assert 'id="wd-document-data"' in html  # the pretty template (fast load)
        assert 'id="id_document"' in html and 'id="id_bindings_schema"' in html
        assert 'id="wd-schema-host"' in html and 'id="wd-bound-host"' in html
        config = response.context["wd_editor"]
        assert config["mode"] == "template"
        assert config["promote"] == [
            {"field": "id_document", "tab": "document", "label": "Document"}
        ]
        # the variables panel treats ``integer`` keys like ``number`` — a
        # numeric input, in whole steps (a zoom binding is not a text
        # field). Preview-only script, pinned as the rendered text: there
        # is no JS harness here.
        assert 'v.type === "integer"' in html
        assert 'input.step = isInteger ? "1" : "any";' in html

    def test_changelist_shows_bound_count_and_seed_state(self, client: Client) -> None:
        template, _rows = _family()
        listing = client.get(reverse("admin:basemaps_mapstyletemplate_changelist"))
        html = listing.content.decode()
        assert template.slug in html
        admin_instance = _template_admin()
        assert admin_instance.bound_count(template) == 2
        assert admin_instance.seed_state_display(template) == "Not seeded"
        template.seed_digest = binding.content_digest(
            binding.template_seeded_content(template.document, template.bindings_schema)
        )
        assert admin_instance.seed_state_display(template) == "Seeded"
        template.bindings_schema = None  # a schema-only edit counts too
        assert admin_instance.seed_state_display(template) == "Customized"
        template.bindings_schema = deepcopy(SCHEMA)
        template.document["name"] = "edited"
        assert admin_instance.seed_state_display(template) == "Customized"

    def test_bound_row_change_form_has_bindings_editor_only(
        self, client: Client
    ) -> None:
        template, rows = _family()
        row = rows["restaurant"]
        response = client.get(_change_url(row))
        assert response.status_code == 200
        html = response.content.decode()
        assert 'id="id_style_bindings"' in html
        assert 'id="wd-detach-btn"' in html
        assert reverse("admin:basemaps_maplayer_detach", args=[row.pk]) in html
        assert 'id="wd-bound-host"' in html and 'id="wd-schema-host"' in html
        assert (
            reverse("admin:basemaps_mapstyletemplate_change", args=[template.pk])
            in html
        )
        assert "/v1/map/styles/restaurant.json?spec=medium" in html  # served at
        # the inline style editor is not offered
        assert 'id="id_style"' not in html
        assert 'id="id_style_url"' not in html
        assert 'id="id_version"' not in html
        assert 'id="id_styl_ignored_rules"' not in html
        config = response.context["wd_editor"]
        assert config["mode"] == "bound"
        assert config["template_id"] == template.pk
        # the bound document is shown read-only (as served)
        assert '"wd-restaurant"' in unescape(html)

    def test_inline_row_change_form_is_unchanged(self, client: Client) -> None:
        row = _inline_row("inline")
        response = client.get(_change_url(row))
        assert response.status_code == 200
        html = response.content.decode()
        assert 'id="id_style"' in html
        assert 'id="id_style_url"' in html and 'id="id_version"' in html
        assert 'id="id_style_bindings"' not in html
        assert 'id="wd-detach-btn"' not in html
        assert response.context["wd_editor"]["mode"] == "layer"
        assert json.loads(response.context["wd_pretty_style"]) == row.style

    def test_add_form_offers_the_three_way_style_source(self, client: Client) -> None:
        response = client.get(reverse("admin:basemaps_maplayer_add"))
        assert response.status_code == 200
        html = response.content.decode()
        assert 'id="id_style"' in html
        assert 'id="id_style_template"' in html
        assert 'id="id_style_bindings"' in html

    def test_fieldsets_by_row_kind(self, superuser: Any) -> None:
        admin_instance = _layer_admin()
        request = Client().get("/").wsgi_request
        request.user = superuser
        inline_fields = _field_names(
            admin_instance.get_fieldsets(request, _inline_row("i"))
        )
        assert {"style", "style_url", "version", "styl_ignored_rules"} <= inline_fields
        template = _make_template()
        bound_fields = _field_names(
            admin_instance.get_fieldsets(request, _bound_row(template, "b"))
        )
        assert {
            "style_template",
            "style_bindings",
            "bound_document_pretty",
        } <= bound_fields
        assert (
            not {"style", "style_url", "version", "styl_ignored_rules"} & bound_fields
        )
        add_fields = _field_names(admin_instance.get_fieldsets(request, None))
        assert {"style", "style_template", "style_bindings"} <= add_fields

    def test_preview_page_links_the_serving_url_of_a_bound_row(
        self, client: Client
    ) -> None:
        template, rows = _family()
        response = client.get(
            reverse("admin:basemaps_maplayer_preview", args=[rows["restaurant"].pk])
        )
        assert response.status_code == 200
        assert 'data-style-url="/v1/map/styles/restaurant.json?spec=medium"' in (
            response.content.decode()
        )

    def test_bound_row_saves_its_bindings_through_the_form(
        self, client: Client
    ) -> None:
        """The real change form: the bindings JSON widget round-trips and
        the model's ``clean()`` gates the save."""
        template, rows = _family()
        row = rows["restaurant"]
        data = {
            **_INLINE_MANAGEMENT,
            "slug": "restaurant",
            "spec": "medium",
            "profile": "full",
            "role": "overlay",
            "style_template": template.pk,
            "order": "0",
            "min_zoom": "5",
            "style_bindings": json.dumps(
                {"category_tree": "restaurant", "cluster_max_zoom": 6}
            ),
        }
        response = client.post(_change_url(row), data)
        assert response.status_code == 302, getattr(response, "context_dict", None) or (
            response.context and response.context.get("errors")
        )
        row.refresh_from_db()
        assert row.style_bindings == {
            "category_tree": "restaurant",
            "cluster_max_zoom": 6,
        }
        # an undeclared key is rejected by clean(), naming it
        bad = client.post(
            _change_url(row),
            {
                **data,
                "style_bindings": json.dumps({"category_tree": "x", "bogus": 1}),
            },
        )
        assert bad.status_code == 200
        assert "bogus" in bad.content.decode()

    def test_template_saves_through_the_form(self, client: Client) -> None:
        """The real change form: both JSON editors round-trip (the hidden
        textareas carry the editor's text)."""
        template, rows = _family()
        document = deepcopy(TEMPLATE)
        document["layers"][0]["layout"]["text-halo-width"] = [
            "step",
            ["zoom"],
            2,
            14,
            2.4,
        ]
        response = client.post(
            _change_url(template), _template_post_data(template, document)
        )
        assert response.status_code == 302
        template.refresh_from_db()
        assert template.document["layers"][0]["layout"]["text-halo-width"][2] == 2
        assert '"wd-restaurant"' not in json.dumps(template.document)  # no bound copy
        assert template.bindings_schema == SCHEMA

    def test_layer_rows_show_their_seed_state(
        self, client: Client, superuser: Any
    ) -> None:
        """Review SF4 (spec "Admin editing…": the derived seed state on
        template rows AND layer rows) — the changelist column and the
        readonly field on inline, bound and new rows alike."""
        template, rows = _family()
        inline = _inline_row("inline")
        bound = rows["restaurant"]
        admin_instance = _layer_admin()
        assert admin_instance.seed_state_display(bound) == "Not seeded"
        MapLayer.objects.filter(pk=bound.pk).update(
            seed_digest=binding.content_digest(binding.row_seeded_content(bound))
        )
        seeded = MapLayer.objects.get(pk=bound.pk)
        assert admin_instance.seed_state_display(seeded) == "Seeded"
        MapLayer.objects.filter(pk=bound.pk).update(
            style_bindings={**GROUPS["restaurant"], "cluster_max_zoom": 6}
        )
        customized = MapLayer.objects.get(pk=bound.pk)
        assert admin_instance.seed_state_display(customized) == "Customized"

        listing = client.get(reverse("admin:basemaps_maplayer_changelist"))
        html = listing.content.decode()
        assert "Seed state" in html and "Not seeded" in html

        request = Client().get("/").wsgi_request
        request.user = superuser
        for row in (customized, inline, None):
            assert "seed_state_display" in _field_names(
                admin_instance.get_fieldsets(request, row)
            )
        # Unfold renders a readonly field as a bare label plus its value
        expected = {customized.pk: "Customized", inline.pk: "Not seeded"}
        for row in (customized, inline):
            html = client.get(_change_url(row)).content.decode()
            assert ">Seed state</label>" in html
            assert expected[row.pk] in html
        html = client.get(reverse("admin:basemaps_maplayer_add")).content.decode()
        assert ">Seed state</label>" in html and "Not seeded" in html

    def test_a_bound_row_without_stored_bindings_opens_on_an_empty_object(
        self, client: Client
    ) -> None:
        """Review nit: a bound row with ``style_bindings = NULL`` (every
        value from the schema defaults) opened an EMPTY editor and never
        produced a first preview until ``{}`` was typed."""
        schema = {
            **SCHEMA,
            "category_tree": {"type": "string", "default": "restaurant"},
            "cluster_max_zoom": {"type": "number", "min": 0, "max": 18, "default": 7},
        }
        template = _make_template(bindings_schema=schema)
        row = _bound_row(template, "restaurant", style_bindings=None)
        assert row.style_bindings is None
        response = client.get(_change_url(row))
        assert response.context["wd_editor"]["mode"] == "bound"
        html = response.content.decode()
        # the editor starts on "{}" in bound mode (the field stays untouched)
        assert "initialEditorText" in html and 'return "{}"' in html
        for raw in ("", "null", "{}"):
            response = _post(
                client,
                reverse("admin:basemaps_maplayer_preview_live"),
                {
                    "shape": "bound",
                    "object_id": row.pk,
                    "template_id": template.pk,
                    "bindings_json": raw,
                },
            )
            assert response.status_code == 200, response.content
            body = response.json()
            assert (
                "&cluster_max_zoom=7"
                in body["bound"]["sources"]["wd-restaurant"]["tiles"][0]
            )
        # saving the form without touching the bindings keeps NULL
        saved = client.post(
            _change_url(row),
            {
                **_INLINE_MANAGEMENT,
                "slug": "restaurant",
                "spec": "medium",
                "profile": "full",
                "role": "overlay",
                "style_template": template.pk,
                "order": "0",
                "min_zoom": "5",
                "style_bindings": "",
            },
        )
        assert saved.status_code == 302
        row.refresh_from_db()
        assert row.style_bindings is None


# ── Detach ─────────────────────────────────────────────────────────────


# ── Stale binding keys (pruned on a template save) ────────────────────


def _retinted() -> dict[str, Any]:
    """A harmless template edit: the halo color."""
    document = deepcopy(TEMPLATE)
    document["layers"][0]["paint"]["text-halo-color"] = "#fcfcfc"
    return document


def _changelist_url() -> str:
    """Where a successful template save lands (Unfold's default button)."""
    return reverse("admin:basemaps_mapstyletemplate_changelist")


@pytest.mark.django_db
class TestStaleKeyPruning:
    """Spec "Stale key is pruned, required rename is explicit" through the
    real admin (review round 1: BLOCKING 1 — nothing called
    ``prune_stale_bindings``; SF3 — the read-only Bound-layers inline ran
    ``MapLayer.clean()`` for every bound row on every template save).
    """

    def test_a_template_save_prunes_stale_keys_with_a_warning(
        self, client: Client
    ) -> None:
        template, rows = _family()
        for slug, row in rows.items():
            MapLayer.objects.filter(pk=row.pk).update(
                style_bindings={**GROUPS[slug], "icon_overlap": None}
            )
        document = _retinted()
        del document["layers"][0]["layout"]["icon-overlap"]  # no longer referenced …
        schema = {
            k: v for k, v in SCHEMA.items() if k != "icon_overlap"
        }  # … nor declared
        response = client.post(
            _change_url(template),
            _template_post_data(template, document, schema),
            follow=True,
        )
        # the save succeeded (a blocked inline would re-render the form; a
        # successful save lands on the changelist) …
        assert response.redirect_chain[0][0] == _changelist_url()
        template.refresh_from_db()
        assert template.bindings_schema == schema
        # … and the bound rows lost the stale key, nothing else
        for slug, row in rows.items():
            row.refresh_from_db()
            assert row.style_bindings == GROUPS[slug]
        shown = list(response.context["messages"])
        assert any(
            "Pruned stale binding key(s) icon_overlap from 2 layer(s)" in str(m)
            and "no longer referenced" in str(m)
            and str(template) in str(m)
            for m in shown
        )
        assert any(m.level_tag == "warning" for m in shown)

    def test_a_save_that_references_every_key_prunes_nothing(
        self, client: Client
    ) -> None:
        template, _rows = _family()
        response = client.post(
            _change_url(template),
            _template_post_data(template, _retinted()),
            follow=True,
        )
        assert response.redirect_chain[0][0] == _changelist_url()
        shown = list(response.context["messages"])
        assert not any("Pruned stale binding" in str(m) for m in shown)
        assert not any(m.level_tag == "warning" for m in shown)

    def test_an_escaped_stale_key_no_longer_blocks_the_template_save(
        self, client: Client
    ) -> None:
        """SF3: a stored binding key the stored template does not declare
        (an ORM write behind ``clean()``) makes ``MapLayer.clean()`` fail
        for that row — it used to block every template save from the
        read-only inline, with no field to show the error. The save now
        goes through, and the prune heals the row."""
        template, rows = _family()
        row = rows["restaurant"]
        MapLayer.objects.filter(pk=row.pk).update(
            style_bindings={**GROUPS["restaurant"], "bogus": 1}
        )
        response = client.post(
            _change_url(template),
            _template_post_data(template, _retinted()),
            follow=True,
        )
        assert response.redirect_chain[0][0] == _changelist_url()
        template.refresh_from_db()
        assert template.document["layers"][0]["paint"]["text-halo-color"] == "#fcfcfc"
        row.refresh_from_db()
        assert row.style_bindings == GROUPS["restaurant"]  # the undeclared key is gone
        assert any(
            "Pruned stale binding key(s) bogus from 1 layer(s)" in str(m)
            for m in response.context["messages"]
        )

    def test_the_bound_layers_inline_never_runs_the_layer_clean(
        self, client: Client, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """SF3, directly: no ``MapLayer.clean()`` (the full style stack,
        styl included) for any bound row while a template is saved — the
        template's own ``clean()`` validates the bound documents."""
        template, _rows = _family()

        def forbidden(self: MapLayer) -> None:
            raise AssertionError(
                "MapLayer.clean() ran for the read-only bound-layers inline"
            )

        monkeypatch.setattr(MapLayer, "clean", forbidden)
        response = client.post(
            _change_url(template), _template_post_data(template, _retinted())
        )
        assert response.status_code == 302

    def test_a_required_rename_is_still_a_rejected_save(self, client: Client) -> None:
        """The other half of the scenario: a key the new document needs
        that no row provides is a REJECTED save naming the row — the
        prune never turns a rejection into a half-applied edit."""
        template, rows = _family()
        document = _retinted()
        document["layers"][0]["paint"]["text-halo-color"] = "{{layer.title}}"
        schema = {**SCHEMA, "title": {"type": "string"}}  # required: no default
        response = client.post(
            _change_url(template), _template_post_data(template, document, schema)
        )
        assert response.status_code == 200  # the form re-rendered with its errors
        html = response.content.decode()
        assert "required binding missing" in html
        assert "restaurant [medium/full]" in html
        template.refresh_from_db()
        assert template.document["layers"][0]["paint"]["text-halo-color"] == "#ffffff"
        for slug, row in rows.items():
            assert MapLayer.objects.get(pk=row.pk).style_bindings == GROUPS[slug]


@pytest.mark.django_db
class TestDetach:
    def test_detach_keeps_the_served_document(self, client: Client) -> None:
        template, rows = _family()
        row = rows["restaurant"]
        before = _served(client, "restaurant")
        bound = row.effective_style()
        assert bound is not None

        detach_layer(row)

        row.refresh_from_db()
        assert row.style == bound
        assert row.style_template is None and row.style_bindings is None
        assert row.version == TEMPLATE_VERSION
        assert row.styl_ignored_rules == ["E022"]
        assert row.is_bound is False
        assert _served(client, "restaurant") == before
        # the other bound row is untouched
        assert rows["tourism"].style_template_id == template.pk

    def test_detach_view_redirects_back_as_an_inline_row(self, client: Client) -> None:
        template, rows = _family()
        row = rows["restaurant"]
        url = reverse("admin:basemaps_maplayer_detach", args=[row.pk])
        assert client.get(url).status_code == 302  # GET never detaches
        row.refresh_from_db()
        assert row.is_bound
        response = client.post(url, follow=True)
        assert response.status_code == 200
        assert response.redirect_chain[0][0] == _change_url(row)
        messages = [str(m) for m in response.context["messages"]]
        assert any("inline copy" in m for m in messages)
        row.refresh_from_db()
        assert not row.is_bound and row.style is not None
        # the page now offers the inline editor
        assert 'id="id_style"' in response.content.decode()

    def test_detach_view_refuses_a_row_that_cannot_bind(self, client: Client) -> None:
        template, rows = _family()
        row = rows["tourism"]
        MapLayer.objects.filter(pk=row.pk).update(style_bindings={})
        response = client.post(
            reverse("admin:basemaps_maplayer_detach", args=[row.pk]), follow=True
        )
        messages = [str(m) for m in response.context["messages"]]
        assert any("not detached" in m and "category_tree" in m for m in messages)
        row.refresh_from_db()
        assert row.is_bound and row.style is None

    def test_detach_view_of_an_inline_row_warns(self, client: Client) -> None:
        row = _inline_row("inline")
        response = client.post(
            reverse("admin:basemaps_maplayer_detach", args=[row.pk]), follow=True
        )
        messages = [str(m) for m in response.context["messages"]]
        assert any("binds no style template" in m for m in messages)

    def test_detach_view_needs_the_change_permission(self, staff: Any) -> None:
        template, rows = _family()
        row = rows["restaurant"]
        staff_client = Client()
        staff_client.force_login(staff)
        response = staff_client.post(
            reverse("admin:basemaps_maplayer_detach", args=[row.pk])
        )
        assert response.status_code == 403
        row.refresh_from_db()
        assert row.is_bound

    def test_changelist_action_needs_the_change_permission(self, staff: Any) -> None:
        """Review SF1: Django offers an action without
        ``allowed_permissions`` to everyone who can open the changelist —
        view-only staff could detach layers. Offered with the change
        permission only, and a forged POST by a view-only user detaches
        nothing."""
        template, rows = _family()
        row = rows["restaurant"]
        staff.user_permissions.add(*_permissions(["view_maplayer"]))  # type: ignore[attr-defined]  # custom user model
        assert "detach_from_template" not in _actions_for(staff)
        staff_client = Client()
        staff_client.force_login(staff)
        changelist = reverse("admin:basemaps_maplayer_changelist")
        assert staff_client.get(changelist).status_code == 200  # may view …
        staff_client.post(
            changelist,
            {"action": "detach_from_template", "_selected_action": [str(row.pk)]},
        )
        row.refresh_from_db()
        assert row.is_bound  # … but not detach
        staff.user_permissions.add(*_permissions(["change_maplayer"]))  # type: ignore[attr-defined]  # custom user model
        assert "detach_from_template" in _actions_for(staff)

    def test_changelist_action_detaches_bound_rows_and_skips_inline(
        self, superuser: Any
    ) -> None:
        template, rows = _family()
        inline = _inline_row("inline")
        admin_instance = _layer_admin()
        request = Client().post("/").wsgi_request
        request.user = superuser
        from django.contrib.messages.storage.fallback import FallbackStorage

        request.session = "session"  # type: ignore[assignment]  # test double: messages storage only reads the session key
        request._messages = FallbackStorage(request)  # type: ignore[attr-defined]  # attribute Django's message middleware sets
        bound = rows["restaurant"].effective_style()
        admin_instance.detach_from_template(
            request, MapLayer.objects.filter(pk__in=[rows["restaurant"].pk, inline.pk])
        )
        rows["restaurant"].refresh_from_db()
        assert rows["restaurant"].style == bound
        assert not rows["restaurant"].is_bound
        inline.refresh_from_db()
        assert inline.style == {"version": 8, "sources": {}, "layers": []}
        text = [str(m) for m in request._messages]  # type: ignore[attr-defined]  # set by the test above
        assert any("1 layer(s) detached" in m for m in text)
        assert any("1 inline layer(s) skipped" in m for m in text)

    def test_detached_row_stays_detached_across_a_seed_run(self) -> None:
        """A detached curator row (a slug the seed does not define) keeps its
        inline document, version and ignore list across a seed run —
        the seed never changes a row's style-source kind on its own."""
        template = _make_template()
        row = _bound_row(template, "curator-poi")
        detach_layer(row)
        document, ignored = row.style, row.styl_ignored_rules
        call_command("map_seed", verbosity=0)
        row.refresh_from_db()
        assert not row.is_bound
        assert row.style == document
        assert row.version == TEMPLATE_VERSION
        assert row.styl_ignored_rules == ignored


# ── Deleting a referenced template ─────────────────────────────────────


@pytest.mark.django_db
class TestTemplateDelete:
    def _delete_url(self, template: MapStyleTemplate) -> str:
        return reverse("admin:basemaps_mapstyletemplate_delete", args=[template.pk])

    def test_referenced_template_is_refused_readably(self, client: Client) -> None:
        template, rows = _family()
        confirmation = client.get(self._delete_url(template))
        assert confirmation.status_code == 200
        response = client.post(self._delete_url(template), {"post": "yes"}, follow=True)
        assert response.status_code == 200  # no 500
        assert response.redirect_chain[0][0] == _change_url(template)
        messages = [str(m) for m in response.context["messages"]]
        assert any(
            "still bound by 2 layer(s)" in m
            and "restaurant [medium/full]" in m
            and "tourism" in m
            for m in messages
        )
        assert MapStyleTemplate.objects.filter(pk=template.pk).exists()
        assert MapLayer.objects.filter(style_template=template).count() == 2

    def test_inactive_bound_rows_still_block_deletion(self, client: Client) -> None:
        template, rows = _family()
        MapLayer.objects.update(is_active=False)
        response = client.post(self._delete_url(template), {"post": "yes"}, follow=True)
        messages = [str(m) for m in response.context["messages"]]
        assert any("still bound" in m for m in messages)
        assert MapStyleTemplate.objects.filter(pk=template.pk).exists()

    def test_no_delete_permission_gets_a_403_not_the_bound_layers(
        self, staff: Any
    ) -> None:
        """Review nit: the bound-layers pre-check ran before the delete
        permission — a user who may only view the template got the names
        of the layers bound to it instead of Django's 403."""
        template, rows = _family()
        staff.user_permissions.add(*_permissions(["view_mapstyletemplate"]))  # type: ignore[attr-defined]  # custom user model
        staff_client = Client()
        staff_client.force_login(staff)
        response = staff_client.post(self._delete_url(template), {"post": "yes"})
        assert response.status_code == 403
        assert "restaurant" not in response.content.decode()
        assert MapStyleTemplate.objects.filter(pk=template.pk).exists()

    def test_unreferenced_template_is_deleted(self, client: Client) -> None:
        template, rows = _family()
        MapLayer.objects.all().delete()
        response = client.post(self._delete_url(template), {"post": "yes"}, follow=True)
        assert response.redirect_chain[0][0] == reverse(
            "admin:basemaps_mapstyletemplate_changelist"
        )
        assert not MapStyleTemplate.objects.filter(pk=template.pk).exists()


# ── preview_live: the template shape ───────────────────────────────────


def _document_text(**overrides: Any) -> str:
    """The template document as editor text, with values replaced at
    dotted paths (``layers.0.layout.text-halo-width``)."""
    document = deepcopy(TEMPLATE)
    for path, value in overrides.items():
        keys = path.split(".")
        target: Any = document
        for key in keys[:-1]:
            target = target[int(key)] if isinstance(target, list) else target[key]
        last = keys[-1]
        if isinstance(target, list):
            target[int(last)] = value
        else:
            target[last] = value
    return json.dumps(document)


@pytest.mark.django_db
class TestTemplatePreview:
    url = "/admin/basemaps/mapstyletemplate/preview-live/"

    def _post(self, client: Client, payload: dict[str, Any]) -> Any:
        response = _post(client, self.url, payload)
        assert response.status_code == 200, response.content
        return response.json()

    def test_preview_binds_for_the_chosen_layer(self, client: Client) -> None:
        template, rows = _family()
        data = self._post(
            client,
            {
                "template_id": template.pk,
                "subject_layer_id": rows["restaurant"].pk,
                "document_json": _document_text(),
            },
        )
        assert set(data["bound"]["sources"]) == {"wd-restaurant"}
        assert (
            "&cluster_max_zoom=7"
            in data["bound"]["sources"]["wd-restaurant"]["tiles"][0]
        )
        assert data["bound"]["layers"][0]["filter"] == ["==", ["get", "count"], 1]
        assert data["style"]["sources"]["wd-restaurant"]["tiles"][0].startswith(
            TILE_ORIGIN
        )
        assert data["subject"] == rows["restaurant"].pk
        assert data["basemap"] is None  # standalone
        # findings: the document is valid — nothing blocking
        assert not [f for f in data["lint"] if f["severity"] == "error"]
        # the variables panel: one row per schema key, the subject's values
        variables = {row["key"]: row for row in data["variables"]}
        assert set(variables) == set(SCHEMA)
        assert variables["category_tree"]["value"] == "restaurant"
        assert variables["category_tree"]["provided"] is True
        assert variables["raw_filter"]["has_default"] is True
        assert variables["raw_filter"]["value"] == ["==", ["get", "count"], 1]
        assert variables["icon_overlap"]["default"] is None
        assert variables["cluster_max_zoom"]["type"] == "number"

    def test_unprovided_token_is_a_lint_error_by_path(self, client: Client) -> None:
        template, rows = _family()
        MapLayer.objects.filter(pk=rows["tourism"].pk).update(
            style_bindings={"cluster_max_zoom": 9}
        )
        data = self._post(
            client,
            {"template_id": template.pk, "subject_layer_id": rows["tourism"].pk},
        )
        assert data["error"] and "category_tree" in data["error"]
        finding = data["lint"][0]
        assert finding["source"] == "binding"
        assert finding["severity"] == "error"
        assert finding["key"] == "category_tree"
        assert finding["path"] == "$.sources.wd-{{layer.slug}}.tiles[0]"
        assert finding["line"] is None
        assert "style" not in data  # nothing to render
        assert {row["key"] for row in data["variables"]} == set(SCHEMA)

    def test_defaults_only_without_a_subject(self, client: Client) -> None:
        template, _rows = _family()
        data = self._post(client, {"template_id": template.pk})
        # every key has a default except category_tree → the binder names it
        assert data["error"] and "category_tree" in data["error"]
        # … and with the required key given as an override, defaults bind
        data = self._post(
            client,
            {
                "template_id": template.pk,
                "binding_values": {"category_tree": "x", "cluster_max_zoom": 9},
            },
        )
        assert set(data["bound"]["sources"]) == {
            "wd-" + template.slug
        }  # placeholder slug
        assert (
            "icon-overlap" not in data["bound"]["layers"][0]["layout"]
        )  # the null default removes the node
        assert data["subject"] is None
        assert data["parameters"] == []

    def test_panel_overrides_win_and_are_preview_only(self, client: Client) -> None:
        template, rows = _family()
        row = rows["restaurant"]
        data = self._post(
            client,
            {
                "template_id": template.pk,
                "subject_layer_id": row.pk,
                "binding_values": {"cluster_max_zoom": 6, "icon_root": "big"},
            },
        )
        assert (
            "&cluster_max_zoom=6"
            in data["bound"]["sources"]["wd-restaurant"]["tiles"][0]
        )
        assert (
            data["bound"]["layers"][0]["layout"]["icon-image"]
            == "big:mono/amenity.restaurant"
        )
        row.refresh_from_db()
        assert row.style_bindings == GROUPS["restaurant"]  # nothing saved

    def test_unsaved_document_text_is_what_gets_previewed(self, client: Client) -> None:
        template, rows = _family()
        data = self._post(
            client,
            {
                "template_id": template.pk,
                "subject_layer_id": rows["restaurant"].pk,
                "document_json": _document_text(
                    **{"layers.0.layout.text-halo-width": 9}
                ),
                "bindings_schema_json": json.dumps(
                    {**SCHEMA, "extra": {"type": "string"}}
                ),
            },
        )
        assert data["bound"]["layers"][0]["layout"]["text-halo-width"] == 9
        assert "extra" in {
            row["key"] for row in data["variables"]
        }  # the unsaved schema
        template.refresh_from_db()
        assert "extra" not in template.binding_schema()  # nothing saved

    def test_template_json_combined_shape_and_unsaved_template(
        self, client: Client
    ) -> None:
        data = self._post(
            client,
            {
                "template_json": {
                    "document": json.loads(_document_text()),
                    "bindings_schema": SCHEMA,
                    "profile": "full",
                },
                "binding_values": {"category_tree": "x", "cluster_max_zoom": 9},
            },
        )
        assert set(data["bound"]["sources"]) == {"wd-template"}
        assert data["profile"] == "full"

    def test_json_parse_error_is_reported_with_its_line(self, client: Client) -> None:
        template, _rows = _family()
        data = self._post(
            client,
            {
                "template_id": template.pk,
                "document_json": '{"version": 8,\n"layers": [}',
            },
        )
        assert data["lint"][0]["source"] == "json"
        assert data["lint"][0]["line"] == 2

    def test_preview_composes_on_a_basemap(self, client: Client) -> None:
        template, rows = _family()
        basemap = _basemap()
        data = self._post(
            client,
            {
                "template_id": template.pk,
                "subject_layer_id": rows["restaurant"].pk,
                "basemap_slug": basemap.slug,
            },
        )
        assert data["basemap"] == basemap.slug
        # the frontend-parity composition: an overlay's layers insert at the
        # keeper-label band (below its labels), above everything beneath
        assert [layer["id"] for layer in data["style"]["layers"]] == [
            "wd-restaurant",
            "place_point_label_rank_2",
            "road",
        ]

    def test_subject_parameters_resolve(self, client: Client) -> None:
        template, rows = _family()
        row = rows["restaurant"]
        scale = MapParameter.objects.create(
            slug="poi.icon_scale", kind="number", default=1
        )
        MapLayerParameter.objects.create(
            layer=row, parameter=scale, default_override=1.5
        )
        data = self._post(
            client,
            {
                "template_id": template.pk,
                "subject_layer_id": row.pk,
                "document_json": _document_text(
                    **{"layers.0.layout.icon-size": "{{poi.icon_scale}}"}
                ),
            },
        )
        assert data["style"]["layers"][0]["layout"]["icon-size"] == 1.5
        assert data["parameters"] == [
            {"slug": "poi.icon_scale", "kind": "number", "value": 1.5}
        ]
        data = self._post(
            client,
            {
                "template_id": template.pk,
                "subject_layer_id": row.pk,
                "document_json": _document_text(
                    **{"layers.0.layout.icon-size": "{{poi.icon_scale}}"}
                ),
                "parameter_values": {"poi.icon_scale": 2},
            },
        )
        assert data["style"]["layers"][0]["layout"]["icon-size"] == 2

    def test_template_preview_needs_the_template_permission(self, staff: Any) -> None:
        template, rows = _family()
        staff_client = Client()
        staff_client.force_login(staff)
        staff.user_permissions.add(  # type: ignore[attr-defined]  # custom user model
            *self._perms("basemaps", ["change_maplayer", "view_maplayer"])
        )
        denied = _post(
            staff_client,
            self.url,
            {"template_id": template.pk, "subject_layer_id": rows["restaurant"].pk},
        )
        assert denied.status_code == 403
        assert "change_mapstyletemplate" in denied.json()["error"]
        staff.user_permissions.add(
            *self._perms("basemaps", ["change_mapstyletemplate"])
        )  # type: ignore[attr-defined]  # custom user model
        allowed = _post(
            staff_client,
            self.url,
            {"template_id": template.pk, "subject_layer_id": rows["restaurant"].pk},
        )
        assert allowed.status_code == 200

    @staticmethod
    def _perms(app_label: str, codenames: list[str]) -> list[Any]:
        from django.contrib.auth.models import Permission

        return list(
            Permission.objects.filter(
                content_type__app_label=app_label, codename__in=codenames
            )
        )


# ── preview_live: the bound shape ──────────────────────────────────────


@pytest.mark.django_db
class TestBoundPreview:
    url = "/admin/basemaps/maplayer/preview-live/"

    def _post(self, client: Client, payload: dict[str, Any]) -> Any:
        response = _post(client, self.url, payload)
        assert response.status_code == 200, response.content
        return response.json()

    def test_edited_bindings_bind_live(self, client: Client) -> None:
        template, rows = _family()
        row = rows["restaurant"]
        data = self._post(
            client,
            {
                "object_id": row.pk,
                "template_id": template.pk,
                "bindings_json": json.dumps(
                    {"category_tree": "restaurant", "cluster_max_zoom": 4}
                ),
            },
        )
        assert (
            "&cluster_max_zoom=4"
            in data["bound"]["sources"]["wd-restaurant"]["tiles"][0]
        )
        assert data["style"]["sources"]["wd-restaurant"]["minzoom"] == 5
        variables = {v["key"]: v for v in data["variables"]}
        assert variables["cluster_max_zoom"]["value"] == 4
        assert variables["icon_root"]["provided"] is True  # by its default
        assert variables["category_tree"]["is_stored"] is True
        row.refresh_from_db()
        assert row.style_bindings == GROUPS["restaurant"]  # nothing saved

    def test_binding_error_is_reported_by_path(self, client: Client) -> None:
        template, rows = _family()
        data = self._post(
            client,
            {"object_id": rows["restaurant"].pk, "bindings_json": json.dumps({})},
        )
        assert "category_tree" in data["error"]
        assert data["lint"][0]["source"] == "binding"
        assert data["lint"][0]["path"] == "$.sources.wd-{{layer.slug}}.tiles[0]"

    def test_invalid_bindings_json_is_reported_with_its_line(
        self, client: Client
    ) -> None:
        template, rows = _family()
        data = self._post(
            client,
            {"object_id": rows["restaurant"].pk, "bindings_json": '{"a":\n'},
        )
        assert data["lint"][0]["source"] == "json"
        assert data["lint"][0]["line"] == 2

    def test_bound_preview_composes_on_a_basemap(self, client: Client) -> None:
        template, rows = _family()
        basemap = _basemap()
        data = self._post(
            client,
            {
                "object_id": rows["restaurant"].pk,
                "bindings_json": json.dumps(GROUPS["restaurant"]),
                "basemap_slug": basemap.slug,
            },
        )
        assert data["basemap"] == basemap.slug
        assert data["style"]["layers"][0]["id"] == "wd-restaurant"

    def test_an_inline_row_is_not_a_bound_shape(self, client: Client) -> None:
        row = _inline_row("inline")
        response = _post(client, self.url, {"object_id": row.pk, "bindings_json": "{}"})
        assert response.status_code == 400

    def test_bound_preview_needs_the_layer_permission(self, staff: Any) -> None:
        template, rows = _family()
        staff_client = Client()
        staff_client.force_login(staff)
        denied = _post(staff_client, self.url, {"object_id": rows["restaurant"].pk})
        assert denied.status_code == 403
        assert "change_maplayer" in denied.json()["error"]


@pytest.mark.django_db
class TestInlinePreviewContract:
    """The inline-layer shape keeps today's contract (``style_json`` in;
    ``style``/``lint``/``basemap``/``parameters`` out) — with and without
    the explicit ``shape`` key the shared editor now sends."""

    url = "/admin/basemaps/maplayer/preview-live/"

    @pytest.mark.parametrize("shape", [None, "layer"])
    def test_inline_shape(self, client: Client, shape: str | None) -> None:
        row = _inline_row(
            "inline",
            style={
                "version": 8,
                "sources": {
                    "wd-x": {
                        "type": "vector",
                        "tiles": ["{{env:MARTIN_TILE_URL}}/geoplaces/{z}/{x}/{y}.mlt"],
                    }
                },
                "layers": [{"id": "wd-x", "type": "circle", "source": "wd-x"}],
            },
        )
        payload: dict[str, Any] = {
            "style_json": json.dumps(row.style),
            "basemap_slug": None,
            "profile": "full",
            "slug": "inline",
            "object_id": row.pk,
            "parameter_values": {},
        }
        if shape is not None:
            payload["shape"] = shape
        response = _post(client, self.url, payload)
        assert response.status_code == 200, response.content
        data = response.json()
        assert set(data) == {"style", "lint", "basemap", "parameters"}
        assert data["style"]["sources"]["wd-x"]["tiles"][0].startswith(TILE_ORIGIN)
        assert data["basemap"] is None and data["parameters"] == []
        assert not [f for f in data["lint"] if f["severity"] == "error"]


# ── Edit once, every bound layer follows ───────────────────────────────


@pytest.mark.django_db
class TestEditOnce:
    def test_edit_once_every_bound_layer_follows(self, client: Client) -> None:
        template, rows = _family()
        other = _make_template(slug="other")
        _bound_row(other, "other")
        before = {slug: _served(client, slug) for slug in (*rows, "other")}

        template.document["layers"][0]["layout"]["text-halo-width"] = [
            "step",
            ["zoom"],
            2,
            14,
            2.5,
        ]
        template.save()

        for slug in rows:
            served = _served(client, slug)
            assert served["layers"][0]["layout"]["text-halo-width"] == [
                "step",
                ["zoom"],
                2,
                14,
                2.5,
            ]
            assert (
                "&cluster_max_zoom=" + str(GROUPS[slug]["cluster_max_zoom"])
                in (served["sources"][f"wd-{slug}"]["tiles"][0])
            )  # each with its own bindings
            assert served != before[slug]
        assert (
            _served(client, "other") == before["other"]
        )  # no other template's documents


# ── Review round 3, B1: the editor's number form is not an edit ─────────

_HIDDEN_TAG_RE = re.compile(r"<input\b[^>]*>")
_ATTR_RE = re.compile(r"([\w-]+)=\"([^\"]*)\"")


def _editor_form(document: Any) -> Any:
    """A JSON document as the admin editor stores it: the browser's
    round-trip (``JSON.parse`` → ``JSON.stringify``) has one number type,
    so every integral float comes back an integer (``5.0`` → ``5``) and
    nothing else changes."""
    if isinstance(document, float):
        return int(document) if document.is_integer() else document
    if isinstance(document, dict):
        return {key: _editor_form(child) for key, child in document.items()}
    if isinstance(document, list):
        return [_editor_form(child) for child in document]
    return document


def _hidden_fields(form: Any) -> dict[str, list[str]]:
    """``name → posted values`` of a form's fields, each rendered as the
    hidden input its widget would submit with the current value."""
    data: dict[str, list[str]] = {}
    for name in form.fields:
        for tag in _HIDDEN_TAG_RE.findall(form[name].as_hidden()):
            attrs = dict(_ATTR_RE.findall(tag))
            if "name" in attrs:
                values = data.setdefault(unescape(attrs["name"]), [])
                values.append(unescape(attrs.get("value", "")))
    return data


def _unchanged_change_form(response: Any) -> dict[str, list[str]]:
    """The layer change form exactly as the browser posts it UNTOUCHED:
    every field with its current value, the existing inline rows, and no
    extra inline forms."""
    data: dict[str, list[str]] = {}
    for name, values in _hidden_fields(response.context["adminform"].form).items():
        data.setdefault(name, []).extend(values)
    for inline in response.context["inline_admin_formsets"]:
        formset = inline.formset
        prefix = str(formset.prefix)
        existing = list(formset.initial_forms)
        for form in existing:
            for name, values in _hidden_fields(form).items():
                data.setdefault(name, []).extend(values)
        management = _hidden_fields(formset.management_form)
        data[f"{prefix}-TOTAL_FORMS"] = [str(len(existing))]
        data[f"{prefix}-INITIAL_FORMS"] = [str(len(existing))]
        data[f"{prefix}-MIN_NUM_FORMS"] = [
            management.get(f"{prefix}-MIN_NUM_FORMS", ["0"])[0]
        ]
    return data


def _template_payload(template: MapStyleTemplate, document: Any) -> dict[str, str]:
    """The template change form posted with its OWN current values (an
    untouched form) and the given document text."""
    return {
        **_bound_layers_management(template),
        "slug": template.slug,
        "profile": template.profile,
        "name": template.name,
        "description": template.description,
        "version": template.version,
        "styl_ignored_rules": json.dumps(template.styl_ignored_rules),
        "document": json.dumps(document),
        "bindings_schema": json.dumps(template.bindings_schema),
    }


@pytest.mark.django_db
class TestEditorNumberForm:
    """The admin editor's JSON round-trip stores every integral float as an
    integer. A seeded row or template re-saved that way — a no-op to the
    curator — must still read as *seeded* (review round 3, B1): the
    fingerprint ignores number form, so the next seed run neither rewrites
    the content nor reports it customized."""

    def test_a_no_op_save_of_a_seeded_row_keeps_it_seeded(self, client: Client) -> None:
        call_command("map_seed", verbosity=0)
        huts = MapLayer.objects.get(slug="huts", spec="medium", profile="full")
        assert huts.style is not None and huts.seed_state() == "seeded"
        editor_form = _editor_form(huts.style)
        assert json.dumps(editor_form) != json.dumps(huts.style)  # 24 integral floats

        response = client.get(_change_url(huts))
        assert response.status_code == 200
        data = _unchanged_change_form(response)
        assert json.loads(data["style"][0]) == huts.style  # the form round-trips
        data["style"] = [json.dumps(editor_form)]  # the editor's save

        response = client.post(_change_url(huts), data)
        assert response.status_code == 302, (
            getattr(response, "context_dict", None) or response.content[:4000]
        )
        huts.refresh_from_db()
        assert json.dumps(huts.style) == json.dumps(editor_form)  # stored as posted
        assert huts.seed_state() == "seeded"
        out = io.StringIO()
        call_command("map_seed", stdout=out)
        assert "0 customized, 0 detached, 0 reclaimed" in out.getvalue()
        assert "left untouched" not in out.getvalue()

    def test_a_no_op_save_of_a_seeded_template_keeps_it_seeded(
        self, client: Client
    ) -> None:
        call_command("map_seed", verbosity=0)
        template = MapStyleTemplate.objects.get(slug="poi-overlay", profile="full")
        assert template.seed_state() == "seeded"
        editor_form = _editor_form(template.document)
        assert json.dumps(editor_form) != json.dumps(template.document)  # 18 floats

        response = client.post(
            _change_url(template), _template_payload(template, editor_form)
        )
        assert response.status_code == 302, (
            getattr(response, "context_dict", None) or response.content[:4000]
        )
        template.refresh_from_db()
        assert json.dumps(template.document) == json.dumps(editor_form)
        assert template.seed_state() == "seeded"
        out = io.StringIO()
        call_command("map_seed", stdout=out)
        assert "0 created, 0 updated, 3 unchanged" in out.getvalue()
        assert "0 customized, 0 detached, 0 reclaimed" in out.getvalue()
