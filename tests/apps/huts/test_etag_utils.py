"""Hut endpoint ETags follow the embedded categories — their translations,
the symbols they link and their colors: a re-synced icon pack (new glyphs,
new colors) must rotate them like a translation change.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from pytest_django import Settings

from django.core.files.base import ContentFile

from server.apps.categories.models import Category
from server.apps.huts.api.etag_utils import get_categories_content_hash
from server.apps.licenses.models import License
from server.apps.symbols.models import Symbol

SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24"><path d="M0 0"/></svg>'
)


@pytest.fixture(autouse=True)
def _tmp_media(settings: Settings, tmp_path: Path):
    """Keep symbol SVG files out of the repo checkout."""
    settings.MEDIA_ROOT = tmp_path / "media"


@pytest.fixture
def kind(db: None) -> Category:
    _ = db  # pytest-django DB gate
    parent = Category.objects.create(slug="zz-etag", name="ETag")
    return Category.objects.create(slug="hut", parent=parent, name="Hut")


def _hash() -> str:
    return get_categories_content_hash(parent_slugs=("zz-etag",))


def test_categories_hash_tracks_translations(kind: Category) -> None:
    before = _hash()
    assert len(before) == 32
    Category.objects.filter(pk=kind.pk).update(name="Renamed")
    assert _hash() != before


def test_categories_hash_tracks_colors(kind: Category) -> None:
    before = _hash()
    Category.objects.filter(pk=kind.pk).update(color="#115e59")
    assert _hash() != before
    # a second run with unchanged rows is stable
    assert _hash() == _hash()


def test_categories_hash_tracks_symbol_files(kind: Category, db: None) -> None:
    _ = db  # pytest-django DB gate
    before = _hash()
    license = License.objects.create(slug="zz-etag-license", name="Test")
    symbol = Symbol(
        slug="hut",
        style="mono",
        search_text="hut",
        license=license,
        is_active=True,
        review_status="approved",
    )
    symbol.svg_file.save("mono__hut.svg", ContentFile(SVG.encode()), save=True)
    Category.objects.filter(pk=kind.pk).update(symbol_mono=symbol)
    linked = _hash()
    assert linked != before

    # a re-synced pack stores its new glyph under a new file name on the
    # same row (the sync repoints with a query, so no cleanup hook fires)
    symbol.svg_file.save("mono__hut_2.svg", ContentFile(SVG.encode()), save=False)
    Symbol.objects.filter(pk=symbol.pk).update(svg_file=symbol.svg_file.name)
    assert _hash() != linked
