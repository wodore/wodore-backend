"""Style templates: shared documents bound to layer rows (map-style-templates).

Openspec ``map-style-templates``, design D1 (schema) and D8 (rollback
order). PR A's mechanism, behaviour-neutral:

* new ``MapStyleTemplate`` — one row per ``(slug, profile)`` holding the
  layer grammar with ``{{layer.<key>}}`` binding tokens, its
  ``bindings_schema``, the rules ``version`` and styl ignore list the
  bound documents are validated against, and the seed ownership marker;
* ``MapLayer.style_template`` (FK, PROTECT), ``MapLayer.style_bindings``
  and ``MapLayer.seed_digest``;
* the style-source constraint becomes three-way (inline ``style``, external
  ``style_url``, or ``style_template`` — exactly one), plus "bindings only
  on bound rows" and "a bound row's ``version`` is empty".

Both ``seed_digest`` columns declare a DB default (empty) beside the model
default: the PREVIOUS image (rollback step 2, design D8) inserts layer rows
on this schema without knowing the column — its seed deletes and
re-creates ``transport-stops [medium/full]`` on every run, its admin adds
layers — and Django drops a column default once ``AddField`` has run
unless the field declares ``db_default``.

FORWARD is schema-only: at this point no row is bound (the seed still
writes inline styles; bound rows arrive with PR B).
BACKWARD materializes before the old constraint returns: every bound row
gets its bound document as inline ``style`` with the template's
``version`` and styl ignore list, and loses the template reference and
its bindings — then ``style_xor_style_url`` is restored and holds for
every row. It is the safety net of the runbook only: it must not run
while this change's image is serving (the ordered path is
``map_templates_materialize`` with this image, then deploy the previous
image — design D8). A bound row whose document cannot be produced aborts
the whole (atomic) migration naming the row, rather than being lost.
"""

from typing import Any

import pgtrigger.compiler
import pgtrigger.migrations

import django.db.models.deletion
import django.utils.timezone
from django.db import migrations, models

import server.core.models


def materialize_bound_rows(apps: Any, schema_editor: Any) -> None:
    """Backward only — bound rows become inline rows (see the module docstring).

    The data step lives in ``basemaps.binding.materialize_bound_layers``
    so the schema-neutral command and this migration share one
    implementation; it takes the HISTORICAL layer model. The binder is
    imported inside the function (historical import): it is pure, so the
    live module is the right one.
    """
    from server.apps.basemaps.binding import materialize_bound_layers

    layer_model = apps.get_model("basemaps", "MapLayer")
    rows = materialize_bound_layers(layer_model)
    failures = [row for row in rows if row.error is not None]
    if failures:
        details = "; ".join(
            f"{row.slug} [{row.spec}/{row.profile}] ← {row.template}: {row.error}"
            for row in failures
        )
        raise RuntimeError(
            f"cannot materialize {len(failures)} template-bound row(s): {details}"
        )


class Migration(migrations.Migration):
    dependencies = [
        ("basemaps", "0018_maplayer_icon_fk"),
        ("categories", "0029_overlay_categories"),
        ("licenses", "0011_alter_license_slug"),
        ("organizations", "0022_content_hash_logo_files"),
        ("symbols", "0017_sanitize_stored_symbol_svgs"),
    ]

    # Operation order is load-bearing for the reverse (it runs last →
    # first): the materializing RunPython sits AFTER the removal of
    # ``style_xor_style_url`` in the forward list, so when reversed it
    # runs BEFORE the old constraint is re-added — a bound row (neither
    # ``style`` nor ``style_url``) would violate it otherwise. The three
    # new constraints are added while the old one still stands: every
    # legacy row (style XOR style_url) satisfies exactly-one-of-three.
    operations = [
        migrations.CreateModel(
            name="MapStyleTemplate",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True,
                        primary_key=True,
                        serialize=False,
                        verbose_name="ID",
                    ),
                ),
                (
                    "created",
                    server.core.models._AutoCreatedField(
                        default=django.utils.timezone.now,
                        editable=False,
                        verbose_name="created",
                    ),
                ),
                (
                    "modified",
                    server.core.models._AutoLastModifiedField(
                        default=django.utils.timezone.now,
                        editable=False,
                        verbose_name="modified",
                    ),
                ),
                (
                    "slug",
                    models.CharField(
                        help_text=(
                            "Template identity, e.g. 'poi-overlay' — referenced by "
                            "the seed and the admin, never served (not an API field)"
                        ),
                        max_length=100,
                    ),
                ),
                (
                    "profile",
                    models.CharField(
                        choices=[
                            ("full", "full (complete MapLibre style)"),
                            ("subset", "subset (Leaflet-class renderable)"),
                        ],
                        default="full",
                        help_text=(
                            "Rendering profile of the bound documents — a layer row "
                            "can only bind a template of its own profile"
                        ),
                        max_length=10,
                    ),
                ),
                (
                    "name",
                    models.CharField(
                        blank=True,
                        default="",
                        help_text="Admin label (never served)",
                        max_length=100,
                    ),
                ),
                (
                    "description",
                    models.TextField(
                        blank=True,
                        default="",
                        help_text="Admin note (never served)",
                        max_length=1000,
                    ),
                ),
                (
                    "document",
                    models.JSONField(
                        blank=True,
                        help_text=(
                            "The template — a complete MapLibre style carrying "
                            "{{layer.<key>}} binding tokens, {{param}} parameter "
                            "tokens and {{env:NAME}} tokens"
                        ),
                    ),
                ),
                (
                    "bindings_schema",
                    models.JSONField(
                        blank=True,
                        help_text=(
                            "Declared binding keys: {key: {type: "
                            "string|number|integer|boolean|json, default?, "
                            "min?, max?, description?}} — 'optional' means 'has "
                            "a default'; default null is type-less. Built-ins "
                            "(slug, min_zoom, max_zoom) come from the row "
                            "and cannot be declared."
                        ),
                        null=True,
                    ),
                ),
                (
                    "version",
                    models.CharField(
                        blank=True,
                        default="",
                        help_text=(
                            "Rules the bound documents are validated against — the "
                            "maplibre style-spec release for full (e.g. '26.4.4'), "
                            "the subset revision for subset (e.g. '0.1'); reported "
                            "as the rules version of every layer bound to this template"
                        ),
                        max_length=16,
                    ),
                ),
                (
                    "styl_ignored_rules",
                    models.JSONField(
                        blank=True,
                        help_text=(
                            "Internal validation config (never served): styl rule "
                            'codes to ignore for the bound documents, e.g. ["E022"]; '
                            '["*"] skips styl entirely'
                        ),
                        null=True,
                    ),
                ),
                (
                    "seed_digest",
                    models.CharField(
                        blank=True,
                        default="",
                        db_default="",
                        help_text=(
                            "Ownership marker written by map_seed — the digest of the "
                            "seeded document and bindings schema; the seed overwrites "
                            "the row only while it still hashes to it (a customized "
                            "template is left untouched as a whole row). Empty = "
                            "never seeded."
                        ),
                        max_length=64,
                    ),
                ),
            ],
            options={
                "verbose_name": "Style template",
                "verbose_name_plural": "Style templates",
                "ordering": ("slug", "profile"),
            },
        ),
        migrations.AddConstraint(
            model_name="mapstyletemplate",
            constraint=models.UniqueConstraint(
                fields=("slug", "profile"),
                name="unique_template_slug_profile",
            ),
        ),
        migrations.AddConstraint(
            model_name="mapstyletemplate",
            constraint=models.CheckConstraint(
                condition=models.Q(("profile__in", ["full", "subset"])),
                name="basemaps_mapstyletemplate_profile_valid",
            ),
        ),
        pgtrigger.migrations.AddTrigger(
            model_name="mapstyletemplate",
            trigger=pgtrigger.compiler.Trigger(
                name="upd_mod_148e92ba",
                sql=pgtrigger.compiler.UpsertTriggerSql(
                    func="NEW.modified = NOW(); RETURN NEW;",
                    hash="4235fdb6fa91a55a5fefb3e1b8100fb56ee76032",
                    operation="UPDATE",
                    pgid="pgtrigger_upd_mod_148e92ba_fd837",
                    table="basemaps_mapstyletemplate",
                    when="BEFORE",
                ),
            ),
        ),
        migrations.AddField(
            model_name="maplayer",
            name="style_template",
            field=models.ForeignKey(
                blank=True,
                help_text=(
                    "Shared style document this row binds (map-style-templates): "
                    "exactly one style source — style, style_url or style_template. "
                    "A bound row owns no document and no rules version; its profile "
                    "must equal the template's."
                ),
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="bound_layers",
                to="basemaps.mapstyletemplate",
                verbose_name="Style template",
            ),
        ),
        migrations.AddField(
            model_name="maplayer",
            name="style_bindings",
            field=models.JSONField(
                blank=True,
                help_text=(
                    "Per-row values for the template's {{layer.<key>}} binding "
                    "tokens — admin-only, substituted server-side, never served. "
                    "Validated against the template's bindings_schema; allowed on "
                    "template-bound rows only."
                ),
                null=True,
            ),
        ),
        migrations.AddField(
            model_name="maplayer",
            name="seed_digest",
            field=models.CharField(
                blank=True,
                default="",
                db_default="",
                help_text=(
                    "Ownership marker written by map_seed — the digest of the seeded "
                    "style content (inline style, bindings and the template the row "
                    "binds); the seed overwrites the style only while the row still "
                    "hashes to it. Empty = never seeded."
                ),
                max_length=64,
            ),
        ),
        migrations.AlterField(
            model_name="maplayer",
            name="styl_ignored_rules",
            field=models.JSONField(
                blank=True,
                help_text=(
                    "Internal validation config (never served by the API): styl rule "
                    'codes to ignore for this row, e.g. ["E022"]; ["*"] skips styl '
                    "entirely (external-derived styles). Template-bound rows read "
                    "the template's list."
                ),
                null=True,
            ),
        ),
        migrations.AlterField(
            model_name="maplayer",
            name="version",
            field=models.CharField(
                blank=True,
                default="",
                help_text=(
                    "Rules this document was validated against — the maplibre "
                    "style-spec release for full rows (e.g. '26.4.4'), the subset "
                    "revision for subset rows (e.g. '0.1'); empty for externally "
                    "authored style_url rows and REQUIRED empty on template-bound "
                    "rows (the bound document's rules version is the template's). "
                    "Not to be confused with the style document's internal "
                    '"version": 8 field.'
                ),
                max_length=16,
            ),
        ),
        migrations.AddConstraint(
            model_name="maplayer",
            constraint=models.CheckConstraint(
                condition=(
                    models.Q(
                        style__isnull=False,
                        style_url__isnull=True,
                        style_template__isnull=True,
                    )
                    | models.Q(
                        style__isnull=True,
                        style_url__isnull=False,
                        style_template__isnull=True,
                    )
                    | models.Q(
                        style__isnull=True,
                        style_url__isnull=True,
                        style_template__isnull=False,
                    )
                ),
                name="style_source_exactly_one",
            ),
        ),
        migrations.AddConstraint(
            model_name="maplayer",
            constraint=models.CheckConstraint(
                condition=models.Q(style_template__isnull=False)
                | models.Q(style_bindings__isnull=True),
                name="bindings_require_template",
            ),
        ),
        migrations.AddConstraint(
            model_name="maplayer",
            constraint=models.CheckConstraint(
                condition=models.Q(style_template__isnull=True) | models.Q(version=""),
                name="bound_version_empty",
            ),
        ),
        migrations.RemoveConstraint(
            model_name="maplayer",
            name="style_xor_style_url",
        ),
        # Forward: nothing to materialize (schema-only, no row is bound
        # yet). Reverse: the materializing step above — placed after the
        # constraint removal so it runs first when the list is reversed.
        migrations.RunPython(migrations.RunPython.noop, materialize_bound_rows),
    ]
