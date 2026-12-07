"""``MapLayer.icon`` becomes an icon-library override; menu icons come from categories.

Owner decision 2026-12-07: a layer's menu icon is the mono glyph of its
category (``MapLayerCategory``: primary, then legend, then filter link) —
``icon_url``/``icon_color`` in the layers payload carry it. The
``pack/slug@mono`` reference string (the Fluent Emoji picks the seed used
to carry) is dropped here; the reverse cannot restore it. ``icon`` is
reborn as a nullable FK to ``symbols.Icon`` that overrides the category.
"""

import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("basemaps", "0017_alter_maplayer_role"),
        ("symbols", "0017_sanitize_stored_symbol_svgs"),
    ]

    # Remove + Add, not an in-place AlterField: the stored strings cannot be
    # cast to the FK's bigint, and dropping them is the point.
    operations = [
        migrations.RemoveField(model_name="maplayer", name="icon"),
        migrations.AddField(
            model_name="maplayer",
            name="icon",
            field=models.ForeignKey(
                blank=True,
                help_text=(
                    "Optional icon-library override for the menu icon (rendered "
                    "from its mono glyph); without it the icon is the mono glyph "
                    "of the layer's category (primary, then legend, then filter "
                    "link)"
                ),
                limit_choices_to={"is_active": True},
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="map_layers",
                to="symbols.icon",
                verbose_name="Icon",
            ),
        ),
    ]
