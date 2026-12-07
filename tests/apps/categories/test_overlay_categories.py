"""Migration 0029: the ``overlays`` vocabulary the map layers take their icons from.

Owner decision 2026-12-07: a layer's menu icon is the mono glyph of its
category; the nine route/area overlays (hiking trails, cycling, …) get a
vocabulary of their own — a ROOT ``overlays``, deliberately not under
``map`` (everything below ``map`` is a POI category tree). The colors are
the ``overlays`` iconpack's ``main_color`` values, pinned here (migrations
must not read ``iconpacks/``) and parity-tested against the manifest.
"""

from __future__ import annotations

import importlib
import json
from pathlib import Path

import pytest

from django.apps import apps as global_apps

from server.apps.categories.models import Category

MIGRATION = importlib.import_module(
    "server.apps.categories.migrations.0029_overlay_categories"
)

pytestmark = pytest.mark.django_db

ICONPACKS = Path(__file__).resolve().parents[3] / "iconpacks"

#: luminance of the pale outdoor basemap the colors sit on (0027).
BASEMAP = "#e8eae2"


def _luminance(hex_color: str) -> float:
    def channel(value: float) -> float:
        return value / 12.92 if value <= 0.03928 else ((value + 0.055) / 1.055) ** 2.4

    r, g, b = (int(hex_color[i : i + 2], 16) / 255 for i in (1, 3, 5))
    return 0.2126 * channel(r) + 0.7152 * channel(g) + 0.0722 * channel(b)


def _contrast(a: str, b: str) -> float:
    la, lb = _luminance(a), _luminance(b)
    return (max(la, lb) + 0.05) / (min(la, lb) + 0.05)


class TestSeed:
    def test_forward_creates_the_vocabulary(self) -> None:
        MIGRATION.seed_overlay_categories(global_apps, None)

        root = Category.objects.get(slug="overlays", parent=None)
        assert root.identifier == "root.overlays"
        assert root.is_protected and root.name == "Map overlays"
        for order, (slug, (name, color)) in enumerate(
            MIGRATION.OVERLAY_CATEGORIES.items(), 1
        ):
            category = Category.objects.get(slug=slug, parent=root)
            assert category.identifier == f"overlays.{slug}", slug
            assert (category.name, category.color, category.order) == (
                name,
                color,
                order,
            ), slug
            assert category.is_protected and category.is_active, slug
        assert root.children.count() == len(MIGRATION.OVERLAY_CATEGORIES)

    def test_forward_is_idempotent(self) -> None:
        before = Category.objects.filter(slug="overlays").count()
        MIGRATION.seed_overlay_categories(global_apps, None)
        MIGRATION.seed_overlay_categories(global_apps, None)
        assert Category.objects.filter(slug="overlays").count() == before
        # the test DB already ran the migration
        assert Category.objects.filter(slug="hiking_trails").count() == 1

    def test_reverse_deactivates_and_forward_reactivates(self) -> None:
        """Protected vocabulary is never deleted (the model's doctrine) —
        the reverse deactivates it, a re-run of the forward reactivates."""
        MIGRATION.seed_overlay_categories(global_apps, None)
        MIGRATION.unseed_overlay_categories(global_apps, None)
        root = Category.objects.get(slug="overlays", parent=None)
        assert not root.is_active
        assert not Category.objects.get(slug="hiking_trails").is_active

        MIGRATION.seed_overlay_categories(global_apps, None)
        assert Category.objects.get(slug="overlays", parent=None).is_active
        assert Category.objects.get(slug="hiking_trails").is_active

    def test_the_vocabulary_is_a_root_not_a_map_tree(self) -> None:
        """Below ``map`` every child is a POI category tree (Martin
        sprites, kind contracts, the OSM import's group lookup) — the
        overlay topics must not show up there."""
        MIGRATION.seed_overlay_categories(global_apps, None)
        assert not Category.objects.filter(parent__slug="map", slug="overlays")
        assert Category.objects.get(slug="overlays").parent_id is None


class TestParity:
    def test_colors_match_the_overlays_pack_manifest(self) -> None:
        if not (ICONPACKS / "overlays" / "pack.json").is_file():
            pytest.skip("iconpacks/overlays not present")
        manifest = json.loads((ICONPACKS / "overlays" / "pack.json").read_text())
        assert {
            slug: icon["main_color"] for slug, icon in manifest["icons"].items()
        } == {
            slug: color for slug, (_name, color) in MIGRATION.OVERLAY_CATEGORIES.items()
        }

    def test_every_color_clears_the_basemap_contrast_band(self) -> None:
        low = {
            slug: color
            for slug, (_name, color) in MIGRATION.OVERLAY_CATEGORIES.items()
            if _contrast(color, BASEMAP) < 4.7
        }
        assert not low
