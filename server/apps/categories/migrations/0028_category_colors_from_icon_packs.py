"""Category colors for the Temaki icon packs (every remaining group).

Owner decision (2026-12-05): one iconpack per category group that had none
— tourism, utilities, restaurant, shopping, groceries, food_supply,
health_and_emergency, outdoor_services, services, sport, automotive,
finance, administrative, populated_place, terrain, hydrographic — with
the mono glyphs adopted from open icon sets (Temaki first, otherwise the
icon the OSM tagging schema assigns: Maki, Font Awesome Free), the color
variant being that silhouette in one color per kind, and a plain circle
as primitive. "Also give each a color": the category colors are the
packs' ``main_color`` values (``iconpacks/<pack>/pack.json``).

Unlike 0026 (transport) every shade here is chosen against the pale
outdoor basemap (≈ #e8eae2) up front — all ≥ 4.7:1, the contrast band
0027 established — so no contrast follow-up is needed. Same doctrine as
0018/0022/0026: the group node carries its own pack icon's color, kinds
inherit nothing. Unconditional on purpose (owner-curated recolor).

Reversible: the forward pass snapshots each touched row's previous color
in ``Category.extra["color_pre_0028"]`` (first touch wins — the same place
0022 keeps its GTFS route type) and ``uncolor`` restores from it. Kinds
were not at the model default before (dev carries per-kind colors), so a
"best-effort" reset to the default would lose them.

Rows that do not exist yet when this runs (production lacks the new
groups; ``geoplaces_import_osm`` creates them later with the model default)
get their color through the shipped ``assets/<group>/credits.json``:
``category_sync_assets`` applies ``color`` to every category whose row a
pack owns. This migration covers the rows that exist at deploy time.

``tests/apps/categories/test_temaki_pack_colors.py`` pins the table to
the pack manifests (keep in sync).
"""

from typing import Any

from django.db import migrations

#: ``Category.extra`` key holding the color a row had before this migration.
COLOR_SNAPSHOT_KEY = "color_pre_0028"

#: The model default — what a row with no snapshot falls back to.
DEFAULT_COLOR = "#4B8E43"
SUPER_ROOTS = ("amenity", "admin", "natural")

PACK_COLORS: dict[str, dict[str, str]] = {
    "tourism": {
        "tourism": "#115e59",
        "artwork": "#9f1239",
        "attraction": "#92400e",
        "hiking_post": "#166534",
        "information": "#1d4ed8",
        "memorial": "#52525b",
        "museum": "#6d28d9",
        "viewpoint": "#155e75",
    },
    "utilities": {
        "utilities": "#475569",
        "bench": "#78350f",
        "drinking_water": "#0369a1",
        "firepit": "#9a3412",
        "picnic_area": "#854d0e",
        "shower": "#155e75",
        "toilets": "#7e22ce",
        "waste_disposal": "#3f6212",
    },
    "restaurant": {
        "bar": "#9f1239",
        "cafe": "#78350f",
        "fast_food": "#b91c1c",
        "food_court": "#9a3412",
        "ice_cream": "#be185d",
        "pub": "#854d0e",
    },
    "shopping": {
        "shopping": "#a21caf",
        "books": "#6d28d9",
        "clothes": "#be185d",
        "electronics": "#4338ca",
        "gift": "#9d174d",
        "hardware": "#92400e",
        "jewelry": "#7e22ce",
        "mall": "#86198f",
        "shoe": "#701a75",
        "store": "#5b21b6",
        "toys": "#be123c",
    },
    "groceries": {
        "groceries": "#065f46",
        "bakery": "#9a3412",
        "beverages": "#9f1239",
        "butcher": "#7f1d1d",
        "cheese_shop": "#854d0e",
        "convenience": "#b91c1c",
        "dairy": "#0369a1",
        "deli": "#be185d",
        "farm": "#3f6212",
        "farm_shop": "#3f6212",
        "greengrocer": "#166534",
        "supermarket": "#065f46",
        "vending_machine": "#4b5563",
    },
    "health_and_emergency": {
        "health_and_emergency": "#b91c1c",
        "clinic": "#be123c",
        "dentist": "#155e75",
        "doctor": "#1d4ed8",
        "fire_station": "#9a3412",
        "hospital": "#991b1b",
        "mountain_rescue": "#7c2d12",
        "optician": "#4338ca",
        "pharmacy": "#166534",
        "police": "#1e3a8a",
    },
    "outdoor_services": {
        "outdoor_services": "#3f6212",
        "bike_rental": "#166534",
        "bike_repair": "#065f46",
        "bike_shop": "#115e59",
        "outdoor_shop": "#854d0e",
        "ski_rental": "#155e75",
        "sports_shop": "#92400e",
    },
    "services": {
        "services": "#5b21b6",
        "computer_repair": "#4338ca",
        "hairdresser": "#be185d",
        "laundry": "#0369a1",
        "tailor": "#7e22ce",
        "veterinary": "#9f1239",
    },
    "sport": {
        "sport": "#1d4ed8",
        "climbing_gym": "#92400e",
        "fitness_center": "#1e40af",
        "playground": "#be185d",
        "skate_park": "#374151",
        "swimming_pool": "#155e75",
    },
    "automotive": {
        "automotive": "#334155",
        "car_rental": "#1e40af",
        "car_wash": "#0369a1",
        "charging_station": "#92400e",
        "fuel": "#7c2d12",
    },
    "finance": {
        "finance": "#065f46",
        "atm": "#b91c1c",
        "bank": "#166534",
    },
    "food_supply": {
        "food_supply": "#065f46",
        "bakery": "#9a3412",
        "beverages": "#9f1239",
        "butcher": "#7f1d1d",
        "cheese_shop": "#854d0e",
        "convenience": "#b91c1c",
        "dairy": "#0369a1",
        "deli": "#be185d",
        "farm": "#3f6212",
        "farm_shop": "#3f6212",
        "greengrocer": "#166534",
        "supermarket": "#065f46",
        "vending_machine": "#4b5563",
    },
    "administrative": {
        "administrative": "#be123c",
        "region": "#9f1239",
    },
    "populated_place": {
        "populated_place": "#854d0e",
        "capital": "#92400e",
        "city": "#9a3412",
        "town": "#713f12",
        "village": "#78350f",
    },
    "terrain": {
        "terrain": "#57534e",
        "peak": "#713f12",
        "pass": "#854d0e",
        "valley": "#3f6212",
        "plateau": "#78350f",
        "ridge": "#92400e",
        "gorge": "#4b5563",
        "hill": "#166534",
        "spur": "#92400e",
        "cape": "#115e59",
        "island": "#155e75",
    },
    "hydrographic": {
        "hydrographic": "#0369a1",
        "lake": "#0369a1",
        "stream": "#155e75",
        "waterfall": "#1d4ed8",
        "glacier": "#475569",
        "reservoir": "#075985",
        "bay": "#0c4a6e",
    },
}

#: Group nodes that show another pack's glyph — their pack ships no icon of
#: its own — keep the color the pack picked for them (within the contrast
#: band), so the node and its same-named kind match. ``restaurant`` shows
#: the accommodation hut-type glyph; that hut type's own palette
#: (#E53E3E, outside the band) is legacy and left alone.
NODE_COLORS: dict[str, str] = {"restaurant": "#115e59"}


def _group(Category: Any, slug: str) -> Any | None:
    """The contract-group row (children of the map super-roots)."""
    return Category.objects.filter(slug=slug, parent__slug__in=SUPER_ROOTS).first()


def _rows(Category: Any) -> list[tuple[Any, dict[str, str]]]:
    """Every pack present in the tree with its colors — a node without an
    icon of its own (``NODE_COLORS``) leads with that color, so the recolor
    reaches it through the same ``slug == group`` rule as the others."""
    return [
        (
            group,
            {slug: NODE_COLORS[slug], **colors} if slug in NODE_COLORS else colors,
        )
        for slug, colors in PACK_COLORS.items()
        if (group := _group(Category, slug)) is not None
    ]


def _targets(group: Any, slug: str) -> list[Any]:
    """The rows a pack color applies to: the group node when the slug is the
    group's own, and every child of that slug (``restaurant.restaurant``
    sits right next to the ``restaurant`` node and shares its glyph)."""
    targets: list[Any] = []
    if slug == group.slug:
        targets.append(group)
    targets.extend(group.children.filter(slug=slug))
    return targets


def recolor(apps: Any, _schema_editor: Any) -> None:
    Category = apps.get_model("categories", "Category")

    for group, colors in _rows(Category):
        for slug, color in colors.items():
            for row in _targets(group, slug):
                extra = dict(row.extra or {})
                if row.color == color and COLOR_SNAPSHOT_KEY in extra:
                    continue
                extra.setdefault(COLOR_SNAPSHOT_KEY, row.color)
                row.extra = extra
                row.color = color
                row.save(update_fields=["color", "extra"])


def uncolor(apps: Any, _schema_editor: Any) -> None:
    """Restore every touched row's color from its snapshot."""
    Category = apps.get_model("categories", "Category")

    for group, colors in _rows(Category):
        for slug in colors:
            for row in _targets(group, slug):
                extra = dict(row.extra or {})
                previous = extra.pop(COLOR_SNAPSHOT_KEY, None)
                if previous is None:
                    continue
                row.extra = extra
                row.color = previous
                row.save(update_fields=["color", "extra"])


class Migration(migrations.Migration):
    dependencies = [
        ("categories", "0027_transport_colors_contrast"),
    ]

    operations = [
        migrations.RunPython(recolor, uncolor),
    ]
