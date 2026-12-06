"""The 0028 Temaki-pack category colors: apply, reverse, and pack parity.

The migration hard-codes the pack ``main_color`` values (migrations must
not read ``iconpacks/`` — the directory is not shipped in containers),
so this suite pins the table against the real manifests and covers the
apply/reverse pair on the seeded tree: the forward pass snapshots each
touched row's previous color in ``Category.extra`` and ``uncolor`` restores
exactly that — kinds were not at the model default before.
"""

from __future__ import annotations

import importlib
import json
from pathlib import Path

import pytest

from django.apps import apps as global_apps

from server.apps.categories.models import Category

MIGRATION = importlib.import_module(
    "server.apps.categories.migrations.0028_category_colors_from_icon_packs"
)

pytestmark = pytest.mark.django_db

ICONPACKS = Path(__file__).resolve().parents[3] / "iconpacks"

#: luminance of the pale outdoor basemap the legend colors sit on (0027).
BASEMAP = "#e8eae2"


def _luminance(hex_color: str) -> float:
    def channel(value: float) -> float:
        return value / 12.92 if value <= 0.03928 else ((value + 0.055) / 1.055) ** 2.4

    r, g, b = (int(hex_color[i : i + 2], 16) / 255 for i in (1, 3, 5))
    return 0.2126 * channel(r) + 0.7152 * channel(g) + 0.0722 * channel(b)


def _contrast(a: str, b: str) -> float:
    la, lb = _luminance(a), _luminance(b)
    return (max(la, lb) + 0.05) / (min(la, lb) + 0.05)


def _manifest_colors() -> dict[str, dict[str, str]]:
    return {
        pack_dir.name: {
            kind: icon["main_color"]
            for kind, icon in json.loads(pack_file.read_text())["icons"].items()
        }
        for pack_dir in sorted(ICONPACKS.iterdir())
        if (pack_file := pack_dir / "pack.json").is_file()
        and pack_dir.name in MIGRATION.PACK_COLORS
    }


class TestPackParity:
    def test_table_matches_the_pack_manifests(self) -> None:
        if not ICONPACKS.is_dir():  # deployed-container style checkout
            pytest.skip("iconpacks/ not present")
        assert MIGRATION.PACK_COLORS == _manifest_colors()

    def test_every_color_is_group_node_plus_kinds(self) -> None:
        for group, colors in MIGRATION.PACK_COLORS.items():
            node_color = colors.get(group) or MIGRATION.NODE_COLORS.get(group)
            assert node_color, f"{group}: the group node needs its own color"
            assert len(set(colors.values())) >= 2, f"{group}: one color for everything?"

    def test_node_colors_are_only_for_packs_without_their_own_glyph(self) -> None:
        """A node color that shadowed an icon's ``main_color`` would be a
        second source of truth."""
        for group in MIGRATION.NODE_COLORS:
            assert group in MIGRATION.PACK_COLORS
            assert group not in MIGRATION.PACK_COLORS[group]

    def test_every_color_clears_the_basemap_contrast_band(self) -> None:
        low = {
            (group, kind): color
            for group, colors in MIGRATION.PACK_COLORS.items()
            for kind, color in colors.items()
            if _contrast(color, BASEMAP) < 4.7
        }
        assert not low
        # a node without its own icon keeps a color of its own — same band
        assert not {
            group: color
            for group, color in MIGRATION.NODE_COLORS.items()
            if _contrast(color, BASEMAP) < 4.7
        }


_PACK = {"zz-g": {"zz-g": "#111111", "kind": "#222222"}}


class TestRecolor:
    @pytest.fixture
    def tree(self, monkeypatch: pytest.MonkeyPatch) -> Category:
        """``amenity > zz-g`` with a plain kind and a kind named like the group."""
        monkeypatch.setattr(MIGRATION, "PACK_COLORS", _PACK)
        amenity = Category.objects.get(slug="amenity", parent__slug="map")
        group, _created = Category.objects.get_or_create(
            slug="zz-g", parent=amenity, defaults={"name": "Group", "order": 50}
        )
        Category.objects.get_or_create(
            slug="kind", parent=group, defaults={"name": "Kind"}
        )
        Category.objects.get_or_create(
            slug="zz-g", parent=group, defaults={"name": "Same"}
        )
        empty: dict[str, str] = {}
        rows: list[Category] = [group, *group.children.all()]
        for row in rows:
            row.extra = empty
            row.save(update_fields=["extra"])
        return group

    def test_recolor_sets_group_kind_and_the_same_named_kind(
        self, tree: Category
    ) -> None:
        MIGRATION.recolor(global_apps, None)
        tree.refresh_from_db()
        assert tree.color == "#111111"
        assert Category.objects.get(slug="kind", parent=tree).color == "#222222"
        # ``restaurant.restaurant`` sits next to the ``restaurant`` node and shares its glyph
        assert Category.objects.get(slug="zz-g", parent=tree).color == "#111111"

    def test_a_node_without_its_own_glyph_takes_the_node_color(
        self, monkeypatch: pytest.MonkeyPatch, tree: Category
    ) -> None:
        """``restaurant``: the pack ships no icon named like the group; the
        node and its same-named kind still get a color of their own."""
        monkeypatch.setattr(MIGRATION, "PACK_COLORS", {"zz-g": {"kind": "#222222"}})
        monkeypatch.setattr(MIGRATION, "NODE_COLORS", {"zz-g": "#333333"})
        MIGRATION.recolor(global_apps, None)
        tree.refresh_from_db()
        assert tree.color == "#333333"
        assert Category.objects.get(slug="zz-g", parent=tree).color == "#333333"
        assert Category.objects.get(slug="kind", parent=tree).color == "#222222"

        MIGRATION.uncolor(global_apps, None)

        tree.refresh_from_db()
        assert tree.color == "#4B8E43"
        assert MIGRATION.COLOR_SNAPSHOT_KEY not in tree.extra

    def test_forward_snapshots_the_previous_color_once(self, tree: Category) -> None:
        tree.color = "#abcdef"
        tree.save(update_fields=["color"])
        MIGRATION.recolor(global_apps, None)
        MIGRATION.recolor(global_apps, None)  # idempotent, snapshot kept
        tree.refresh_from_db()
        assert tree.color == "#111111"
        assert tree.extra[MIGRATION.COLOR_SNAPSHOT_KEY] == "#abcdef"
        kind = Category.objects.get(slug="kind", parent=tree)
        assert (
            kind.extra[MIGRATION.COLOR_SNAPSHOT_KEY] == "#4B8E43"
        )  # the model default

    def test_uncolor_restores_exactly_what_was_there(self, tree: Category) -> None:
        tree.color = "#abcdef"
        tree.save(update_fields=["color"])
        Category.objects.get(slug="kind", parent=tree).delete()
        MIGRATION.recolor(global_apps, None)
        # a kind created after the migration, never recolored
        late = Category.objects.create(slug="kind", parent=tree, color="#0f0f0f")

        MIGRATION.uncolor(global_apps, None)

        tree.refresh_from_db()
        assert tree.color == "#abcdef"
        assert MIGRATION.COLOR_SNAPSHOT_KEY not in tree.extra
        late.refresh_from_db()
        assert late.color == "#0f0f0f"  # never recolored → untouched
        same = Category.objects.get(slug="zz-g", parent=tree)
        assert same.color == "#4B8E43"
        assert MIGRATION.COLOR_SNAPSHOT_KEY not in same.extra

    def test_group_missing_from_the_tree_is_skipped(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A group row that is not seeded here must not raise."""
        monkeypatch.setattr(
            MIGRATION, "PACK_COLORS", {**_PACK, "zz-nope": {"zz-nope": "#123456"}}
        )
        MIGRATION.recolor(global_apps, None)  # no error
        MIGRATION.uncolor(global_apps, None)
