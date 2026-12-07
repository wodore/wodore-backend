"""Map-overlay topics become categories — the layer icons come from them.

Owner decision 2026-12-07: a map layer's menu icon is the mono glyph of
the layer's category (an icon-library override on ``MapLayer.icon``
aside), and the Fluent Emoji references the seed used to carry go away.
The POI overlays already link their group node (``MapLayerCategory``,
``filter`` + ``legend``); the nine route/area overlays — hiking trails,
cycling, mountain biking, ski slopes, ski tours, snowshoe routes, steep
slopes, wildlife reserves, guard-dog pastures — had no category at all.

They get a vocabulary of their own: a ROOT ``overlays`` (like ``role``,
``uri``, ``mode``), deliberately not under ``map`` — everything below
``map`` is a POI category tree (Martin sprites in ``martin_sync``, kind
contracts, the OSM import's group lookup). The ``overlays`` iconpack
(``iconpacks/overlays``) ships the glyphs; the colors below are the
pack's ``main_color`` values (parity-tested in
``tests/apps/categories/test_overlay_categories.py``), all ≥ 4.7:1
against the pale outdoor basemap like migrations 0026–0028.

Historical models skip computed-field signals (0067 doctrine): the
computed ``identifier`` is written explicitly.

Reverse deactivates the vocabulary — protected rows are never deleted
(the model's doctrine); the layer links stay and are skipped while the
categories are inactive, and a re-run of the forward reactivates them.
"""

from typing import Any

from django.db import migrations

#: category slug → (name, color); the order is the legend/menu order.
OVERLAY_CATEGORIES: dict[str, tuple[str, str]] = {
    "hiking_trails": ("Hiking trails", "#b91c1c"),
    "cycling": ("Cycling routes", "#1d4ed8"),
    "mtb": ("Mountain bike routes", "#7c2d12"),
    "ski_slopes": ("Ski slopes", "#0c4a6e"),
    "ski_tours": ("Ski tours", "#475569"),
    "snowshoe_tours": ("Snowshoe routes", "#0369a1"),
    "steep_terrain": ("Steep slopes", "#57534e"),
    "wildlife_protection": ("Protected nature areas", "#3f6212"),
    "alpine_pastures": ("Livestock guard dog pastures", "#854d0e"),
}

ROOT_SLUG = "overlays"
ROOT_NAME = "Map overlays"


def _identifier(parent: Any | None, slug: str) -> str:
    """The computed ``Category.identifier`` expression, inlined."""
    return f"{parent.slug}.{slug}" if parent is not None else f"root.{slug}"


def seed_overlay_categories(apps: Any, _schema_editor: Any) -> None:
    Category = apps.get_model("categories", "Category")

    root = Category.objects.filter(parent=None, slug=ROOT_SLUG).first()
    if root is None:
        root = Category.objects.create(
            parent=None,
            slug=ROOT_SLUG,
            identifier=_identifier(None, ROOT_SLUG),
            name=ROOT_NAME,
            is_protected=True,
            order=0,
        )
    elif not root.is_active:
        # a previous reverse deactivated the vocabulary
        root.is_active = True
        root.save(update_fields=["is_active"])
    for order, (slug, (name, color)) in enumerate(OVERLAY_CATEGORIES.items(), 1):
        values: dict[str, Any] = {
            "identifier": _identifier(root, slug),
            "name": name,
            "color": color,
            "is_protected": True,
            "is_active": True,
            "order": order,
        }
        # plain get/create/save — update_or_create locks through the live
        # manager's queryset (a nullable join), which Postgres refuses
        category = Category.objects.filter(parent=root, slug=slug).first()
        if category is None:
            Category.objects.create(parent=root, slug=slug, **values)
            continue
        for field, value in values.items():
            setattr(category, field, value)
        category.save(update_fields=list(values))


def unseed_overlay_categories(apps: Any, _schema_editor: Any) -> None:
    Category = apps.get_model("categories", "Category")

    root = Category.objects.filter(parent=None, slug=ROOT_SLUG).first()
    if root is None:
        return
    # protected vocabulary is never deleted — deactivate instead (the
    # model's own doctrine); the layer links stay and are skipped while
    # the categories are inactive, a re-run of the forward reactivates
    Category.objects.filter(
        parent=root, slug__in=tuple(OVERLAY_CATEGORIES)
    ).update(is_active=False)
    if root.is_active:
        root.is_active = False
        root.save(update_fields=["is_active"])


class Migration(migrations.Migration):
    dependencies = [
        ("categories", "0028_category_colors_from_icon_packs"),
    ]

    operations = [
        migrations.RunPython(seed_overlay_categories, unseed_overlay_categories),
    ]
