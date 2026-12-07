"""The map layers' menu icons: ``icon_url`` / ``icon_color``.

Owner decision 2026-12-07: a layer's icon is the mono glyph of its
category — the ``primary`` link, else the first ``legend`` link, else the
first ``filter`` link — unless an icon-library override (``MapLayer.icon``)
is set. The icon-library reference string is gone from the payload;
``icon_badge`` is untouched.

The migrations-built test DB carries the category tree but no POI groups
beyond accommodation/availability/transport, so the tests lean on the
layers whose categories exist: ``accommodations``, ``huts`` and the
route/area overlays with their ``overlays`` vocabulary.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from pytest_django import Settings

from django.core.cache import cache
from django.core.files.base import ContentFile
from django.core.management import call_command
from django.test import Client

from server.apps.basemaps.api import _layer_version
from server.apps.basemaps.models import MapLayer, MapLayerCategory
from server.apps.categories.models import Category
from server.apps.licenses.models import License
from server.apps.organizations.models import Organization
from server.apps.symbols.models import Icon, Symbol, SymbolCollection

pytestmark = pytest.mark.django_db

SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24"><path d="M0 0"/></svg>'
)
OTHER_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24">'
    '<circle cx="12" cy="12" r="6"/></svg>'
)
FIELDS = "fields[map_layers]=slug,icon_url,icon_color,icon_badge"


@pytest.fixture(autouse=True)
def _tmp_media(settings: Settings, tmp_path: Path):
    """Keep symbol SVG files out of the repo checkout."""
    settings.MEDIA_ROOT = tmp_path / "media"


def _mono(slug: str, content: str = SVG) -> Symbol:
    license, _created = License.objects.get_or_create(slug="zz-license", name="ZZ")
    symbol = Symbol(
        slug=slug,
        style="mono",
        search_text=slug,
        license=license,
        is_active=True,
        review_status="approved",
    )
    symbol.svg_file.save(f"mono__{slug}.svg", ContentFile(content.encode()), save=True)
    return symbol


def _category(slug: str, parent: str) -> Category:
    return Category.objects.get(slug=slug, parent__slug=parent)


def _give(category: Category, slug: str, content: str = SVG) -> None:
    category.symbol_mono = _mono(slug, content)
    category.save(update_fields=["symbol_mono"])


def _layer(slug: str) -> MapLayer:
    layer = MapLayer.objects.filter(slug=slug).first()
    assert layer is not None, slug
    return layer


def _entries(client: Client) -> dict[str, dict[str, Any]]:
    # the layers ETag is cached and rendered bodies are cached per ETag
    # (the endpoint's contract) — a fresh catalog version per call keeps
    # the assertions about the current rows
    cache.clear()
    response = client.get(f"/v1/map/layers?role=overlay&{FIELDS}")
    assert response.status_code == 200, response.content
    return {entry["slug"]: entry for entry in response.json()["data"]}


def test_icon_is_the_mono_glyph_of_the_layer_category(client: Client) -> None:
    call_command("map_seed", verbosity=0)
    accommodation = _category("accommodation", "amenity")
    _give(accommodation, "accommodation")
    _give(_category("cycling", "overlays"), "cycling")
    MapLayer.objects.create(
        slug="zz-bare",
        role=MapLayer.Role.overlay,
        name="Bare",
        spec="medium",
        profile="full",
        style_url="https://example.org/zz-bare.json",
    )

    entries = _entries(client)

    # POI overlay: filter + legend links to the group node
    assert "mono__accommodation" in entries["accommodations"]["icon_url"]
    assert entries["accommodations"]["icon_color"] == accommodation.color
    # route/area overlay: a primary link into the overlays vocabulary
    assert "mono__cycling" in entries["cycling"]["icon_url"]
    assert entries["cycling"]["icon_color"] == "#1d4ed8"
    # no category, no override: nothing to show
    assert entries["zz-bare"]["icon_url"] is None
    assert entries["zz-bare"]["icon_color"] is None
    # the icon-library reference is gone; the badge stays
    assert "icon" not in entries["accommodations"]
    assert entries["cycling"]["icon_badge"] == ""
    assert entries["ch.swisstopo.swisstlm3d-wanderwege"]["icon_badge"] == "ch"


def test_categories_are_picked_primary_then_legend_then_filter(
    client: Client,
) -> None:
    call_command("map_seed", verbosity=0)
    layer = _layer("cycling")
    cycling = _category("cycling", "overlays")
    ski_slopes = _category("ski_slopes", "overlays")
    _give(cycling, "cycling")
    _give(ski_slopes, "ski_slopes")
    _give(_category("mtb", "overlays"), "mtb")
    MapLayerCategory.objects.create(layer=layer, category=cycling, use="filter")
    MapLayerCategory.objects.create(layer=layer, category=ski_slopes, use="legend")
    # the seed links the overlay's own category as primary — drop it to
    # see the use order at all
    MapLayerCategory.objects.filter(layer=layer, use="primary").delete()

    # legend beats filter …
    assert "mono__ski_slopes" in _entries(client)["cycling"]["icon_url"]
    # … but a primary link beats both
    MapLayerCategory.objects.create(
        layer=layer, category=_category("mtb", "overlays"), use="primary"
    )
    assert "mono__mtb" in _entries(client)["cycling"]["icon_url"]


def test_override_icon_wins_and_carries_no_color(client: Client) -> None:
    call_command("map_seed", verbosity=0)
    _give(_category("accommodation", "amenity"), "accommodation")
    org = Organization.objects.create(slug="zz-pack-org", name="ZZ")
    pack = SymbolCollection.objects.create(slug="zz-pack", source_org=org)
    icon = Icon.objects.create(
        pack=pack, slug="zz-rider", symbol_mono=_mono("zz-rider", OTHER_SVG)
    )
    for layer in MapLayer.objects.filter(slug="huts"):
        layer.icon = icon
        layer.save(update_fields=["icon"])

    entry = _entries(client)["huts"]
    assert "mono__zz-rider" in entry["icon_url"]
    assert entry["icon_color"] is None


def test_layer_version_rotates_with_the_icon_inputs() -> None:
    call_command("map_seed", verbosity=0)
    before = _layer_version("huts")
    accommodation = _category("accommodation", "amenity")
    _give(accommodation, "accommodation")
    linked = _layer_version("huts")
    assert linked != before
    _give(accommodation, "accommodation-2", OTHER_SVG)
    recolored_ready = _layer_version("huts")
    assert recolored_ready != linked  # another glyph file
    accommodation.color = "#123456"
    accommodation.save(update_fields=["color"])
    assert _layer_version("huts") != recolored_ready  # another tint
