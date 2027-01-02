"""Map layer models — the backend catalog for overlays and basemaps.

Design references: ``openspec/changes/map-layer-catalog/`` and
``_work/261012_overlays_basemaps_backend.md`` (decisions D1–D9).

Key invariants enforced here:

* ``(slug, spec, profile)`` is unique — the same logical layer may
  exist as device-tier variants (``low`` / ``medium`` / ``high``) ×
  capability profiles (``full`` / ``subset`` — openspec
  style-profiles-subset); the slug alone stays the identity for groups
  and (later) user preferences.
* Exactly one style source per layer (map-style-templates D1): inline
  ``style`` JSONB (MapLibre ``StyleSpecification``) XOR ``style_url``
  (externally authored style) XOR ``style_template`` (a shared
  :class:`MapStyleTemplate` bound to the row through ``style_bindings``
  — :mod:`server.apps.basemaps.binding`). Bound rows keep no ``version``
  of their own and own no document: the template does.
* Styles reference parameters as standalone JSON token nodes
  (``"{{param.slug}}"``); unknown tokens are rejected on save. The
  ``layer.`` prefix is reserved for binding tokens.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from datetime import datetime
from typing import TYPE_CHECKING, Any, ClassVar, override

from modeltrans.fields import TranslationField

from django.contrib.gis.db.models import MultiPolygonField
from django.core.exceptions import NON_FIELD_ERRORS, ValidationError
from django.db import models
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from server.core.models import TimeStampedModel

from . import binding, validation

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from django.db.models import QuerySet
else:
    try:  # runtime import for the isinstance check in pick_variant
        from django.db.models import QuerySet
    except ImportError:  # pragma: no cover
        QuerySet = None  # type: ignore[assignment]


class MapSlot(TimeStampedModel):
    """Insertion slot — where overlay layers render relative to the basemap.

    Rows, not code: adding a slot (e.g. a label-level slot for layers that
    must render above basemap labels) is a data change. Seeded bottom to
    top as ``background`` (area overlays), ``routes`` (line overlays),
    ``places`` (point/symbol overlays) and ``ways`` (the reserve at the
    label band). A slot names a stratum of EVERY basemap: each basemap row
    carries one anchor per slot (:attr:`MapLayer.anchors`), and a client
    inserts an overlay before its slot's anchor — so overlays of different
    slots never compete for one insertion point (owner 2026-12-10: huts
    drew under ski routes while both sat in ``ways``).
    """

    slug = models.SlugField(
        max_length=30,
        unique=True,
        db_index=True,
        help_text=_("Stable slot identifier (referenced by layers)"),
    )
    label = models.CharField(
        max_length=100,
        default="",
        blank=True,
        help_text=_("Human-readable slot name"),
    )
    i18n = TranslationField(fields=("label",))
    label_i18n: str
    order = models.PositiveSmallIntegerField(
        default=0,
        db_index=True,
        help_text=_("Render order of the slot (lower renders beneath)"),
    )

    class Meta:
        verbose_name = _("Map slot")
        verbose_name_plural = _("Map slots")
        ordering = ("order", "slug")

    def __str__(self) -> str:
        return self.slug


class MapParameter(TimeStampedModel):
    """Customization knob referenced from styles as ``"{{slug}}"`` tokens.

    Scalars (``number``, ``color``, ``boolean``, ``enum``, ``string``,
    ``date``) render as simple controls; widget kinds (``opacity-curve``)
    hold a whole MapLibre expression subtree as their default and render
    as a curve editor. Shared across layers; per-layer defaults override
    via :class:`MapLayerParameter`. Value resolution is most-specific-wins:
    registry default < authored per-layer override < user global override
    < user per-layer override (user levels ship with the preferences lane).
    """

    class Kind(models.TextChoices):
        number = "number", _("number")
        color = "color", _("color")
        boolean = "boolean", _("boolean")
        enum = "enum", _("enum")
        string = "string", _("string")
        date = "date", _("date (runtime)")
        opacity_curve = "opacity-curve", _("opacity curve (widget)")

        @property
        def is_volatile(self) -> bool:
            """Serve-time (volatile) kinds rotate cache keys on their own clock."""
            return self.serve_time_value() is not None

        def serve_time_value(self, now: datetime | None = None) -> str | None:
            """Current value for serve-time (volatile) kinds, else ``None``.

            Volatile kinds bake a serve-time value into resolved style
            documents on their own clock — ``date`` resolves to the
            local date, so those bodies rotate daily. Every cache key
            derived from the content (render-cache digest, ``?v=``
            style-version token, catalog version) must fold this value
            in, or a cached/immutably-served document could outlive its
            content. ``now`` pins the clock for tests.
            """
            if self == self.date:
                current = (
                    timezone.localdate(now) if now is not None else timezone.localdate()
                )
                return current.isoformat()
            return None

    KINDS_SCALAR = (
        Kind.number,
        Kind.color,
        Kind.boolean,
        Kind.enum,
        Kind.string,
        Kind.date,
    )

    def serve_time_value(self, now: datetime | None = None) -> str | None:
        """Current serve-time value if this parameter is volatile, else None.

        Delegates to the kind's serve-time clock
        (:meth:`MapParameter.Kind.serve_time_value`). The field attribute
        is typed ``str`` (django-stubs), so the choices member is
        recovered first — no suppression needed.
        """
        return MapParameter.Kind(self.kind).serve_time_value(now)

    slug = models.CharField(
        max_length=100,
        unique=True,
        db_index=True,
        help_text=_("Token name referenced in styles as {{slug}} (dots allowed)"),
    )
    kind = models.CharField(
        max_length=20,
        choices=Kind.choices,
        default=Kind.number,
        db_index=True,
        help_text=_("Value type; determines the settings-tab control"),
    )
    label = models.CharField(
        max_length=100,
        default="",
        blank=True,
        help_text=_("Human-readable label"),
    )
    description = models.TextField(
        max_length=400,
        default="",
        blank=True,
        help_text=_("Explanation shown in the settings UI"),
    )
    i18n = TranslationField(fields=("label", "description"))
    label_i18n: str
    description_i18n: str
    default = models.JSONField(
        null=True,
        blank=True,
        help_text=_(
            "Default value: scalar, or for widget kinds a MapLibre expression subtree"
        ),
    )
    constraints = models.JSONField(
        null=True,
        blank=True,
        help_text=_(
            "Kind-specific constraints (min/max/step/options; stop count for widgets)"
        ),
    )

    class Meta:
        verbose_name = _("Map parameter")
        verbose_name_plural = _("Map parameters")
        ordering = ("kind", "slug")
        constraints = [
            models.CheckConstraint(
                condition=models.Q(
                    kind__in=[
                        "number",
                        "color",
                        "boolean",
                        "enum",
                        "string",
                        "date",
                        "opacity-curve",
                    ]
                ),
                name="basemaps_mapparameter_kind_valid",
            ),
        ]

    def __str__(self) -> str:
        return f"{{{{{self.slug}}}}} ({self.kind})"

    @override
    def clean(self) -> None:
        """Reserve the ``layer.`` prefix for style-template binding tokens.

        Parameter and binding tokens share the ``{{…}}`` syntax
        (``{{poi.icon_scale}}`` vs ``{{layer.slug}}``); a parameter called
        ``layer.*`` would be indistinguishable from a binding and can never
        be linked to a row (map-style-templates D10). The seed upsert
        bypasses model validation and gates the same rule itself.
        """
        super().clean()
        if self.slug.startswith(binding.LAYER_BINDING_PREFIX):
            raise ValidationError(
                {
                    "slug": (
                        f"The {binding.LAYER_BINDING_PREFIX!r} prefix is reserved "
                        "for style-template binding tokens ({{layer.<key>}})."
                    )
                }
            )


class MapCoverage(TimeStampedModel):
    """Clip/coverage polygon (PostGIS) — the country-clip building block.

    Minimal phase-1 shape (WEP010 phase 1 extends this when it lands):
    slug, name, provenance, geometry. The catalog exports each layer's
    coverage as a bbox so clients implement country clipping client-side.
    """

    slug = models.SlugField(
        max_length=50,
        unique=True,
        db_index=True,
        help_text=_("Stable coverage identifier"),
    )
    name = models.CharField(
        max_length=100,
        default="",
        blank=True,
        help_text=_("Human-readable name (e.g. 'Switzerland + Liechtenstein')"),
    )
    provenance = models.TextField(
        max_length=400,
        default="",
        blank=True,
        help_text=_("Data source note (e.g. 'Natural Earth 10m, public domain')"),
    )
    geometry = MultiPolygonField(
        srid=4326,
        help_text=_("Coverage multipolygon (WGS84)"),
    )

    class Meta:
        verbose_name = _("Map coverage")
        verbose_name_plural = _("Map coverages")
        ordering = ("slug",)

    def __str__(self) -> str:
        return self.slug

    @property
    def bbox(self) -> tuple[float, float, float, float] | None:
        """West, south, east, north bounds of the coverage."""
        extent = self.geometry.extent  # type: ignore[attr-defined]
        if not extent:
            return None
        return tuple(extent)


class MapLegend(TimeStampedModel):
    """A layer legend — sections of items explaining the layer's data.

    Slug-level by design: every variant (spec) row of a layer points at
    the same legend (per-variant divergence is possible but discouraged
    — a legend explains the data, which does not change with device
    tier). Category-driven sections resolve their items from the
    category tree at serve time; static items carry colors/widths that
    MAY reference parameter tokens (``{{param}}``) so legends reflect
    user-customized values (resolved client-side like style tokens).
    """

    title = models.CharField(
        max_length=100,
        default="",
        blank=True,
        help_text=_("Legend title (fallback: layer name)"),
    )
    description = models.TextField(
        max_length=1000,
        default="",
        blank=True,
        help_text=_("Legend intro text"),
    )
    i18n = TranslationField(fields=("title", "description"))
    title_i18n: str
    description_i18n: str

    links = models.ManyToManyField(
        "external_links.ExternalLink",
        through="MapLegendLink",
        related_name="map_legends",
        blank=True,
        verbose_name=_("Links"),
        help_text=_("Related external links (more info, sources)"),
    )

    if TYPE_CHECKING:
        # Reverse relations (typed for checkers).
        sections: QuerySet[MapLegendSection]
        legend_links: QuerySet[MapLegendLink]
        layers: QuerySet[MapLayer]

    class Meta:
        verbose_name = _("Map legend")
        verbose_name_plural = _("Map legends")
        ordering = ("pk",)

    def __str__(self) -> str:
        target = self.layers.first() if hasattr(self, "layers") else None
        return f"Legend: {target.slug}" if target else f"Legend #{self.pk}"


class MapLegendSection(TimeStampedModel):
    """Ordered legend section — category-driven or static items."""

    class Type(models.TextChoices):
        symbol_detailed = "symbol_detailed", _("detailed symbols")
        symbol_simple = "symbol_simple", _("simple symbols")
        symbol_mono = "symbol_mono", _("monochrome symbols")
        symbol_dual = "symbol_dual", _("dual symbols")
        line = "line", _("lines")
        area = "area", _("areas")
        point = "point", _("points")

    legend = models.ForeignKey(
        MapLegend,
        on_delete=models.CASCADE,
        related_name="sections",
        db_index=True,
    )
    order = models.PositiveSmallIntegerField(default=0, db_index=True)
    title = models.CharField(max_length=100, default="", blank=True)
    title_i18n: str
    description_i18n: str
    description = models.TextField(max_length=400, default="", blank=True)
    i18n = TranslationField(fields=("title", "description"))
    type = models.CharField(
        max_length=20,
        choices=Type.choices,
        default=Type.symbol_detailed,
        help_text=_("How items in this section render"),
    )
    category = models.ForeignKey(
        "categories.Category",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="legend_sections",
        db_index=True,
        help_text=_(
            "Category-driven section: items resolve from this category "
            "tree (overrides static items)"
        ),
    )

    class Meta:
        verbose_name = _("Legend section")
        verbose_name_plural = _("Legend sections")
        ordering = ("legend", "order", "pk")
        constraints = [
            models.CheckConstraint(
                condition=models.Q(
                    type__in=[
                        "symbol_detailed",
                        "symbol_simple",
                        "symbol_mono",
                        "symbol_dual",
                        "line",
                        "area",
                        "point",
                    ]
                ),
                name="basemaps_maplegendsection_type_valid",
            ),
        ]

    def __str__(self) -> str:
        return self.title or f"Section #{self.pk}"


class MapLegendItem(TimeStampedModel):
    """Static legend item — values may reference parameter tokens."""

    section = models.ForeignKey(
        MapLegendSection,
        on_delete=models.CASCADE,
        related_name="items",
        db_index=True,
    )
    label_i18n: str
    description_i18n: str
    order = models.PositiveSmallIntegerField(default=0, db_index=True)
    label = models.CharField(max_length=100, default="", blank=True)
    description = models.TextField(max_length=400, default="", blank=True)
    i18n = TranslationField(fields=("label", "description"))
    color = models.CharField(
        max_length=100,
        default="",
        blank=True,
        help_text=_(
            "Item color (hex) — may reference a parameter token like "
            "{{trail_color}} so the legend follows user customization"
        ),
    )
    width = models.CharField(
        max_length=50,
        default="",
        blank=True,
        help_text=_(
            "Line/size value — may reference a parameter token (e.g. {{trail_width}})"
        ),
    )
    icon = models.CharField(
        max_length=100,
        default="",
        blank=True,
        help_text=_("Icon library reference (optional)"),
    )

    class Meta:
        verbose_name = _("Legend item")
        verbose_name_plural = _("Legend items")
        ordering = ("section", "order", "pk")

    def __str__(self) -> str:
        return self.label or f"Item #{self.pk}"


class MapLegendLink(TimeStampedModel):
    """Ordered legend ↔ external link join."""

    legend = models.ForeignKey(
        MapLegend,
        on_delete=models.CASCADE,
        related_name="legend_links",
        db_index=True,
    )
    link = models.ForeignKey(
        "external_links.ExternalLink",
        on_delete=models.CASCADE,
        related_name="legend_link_joins",
        db_index=True,
    )
    order = models.PositiveSmallIntegerField(default=0)

    class Meta:
        verbose_name = _("Legend link")
        verbose_name_plural = _("Legend links")
        ordering = ("legend", "order", "pk")
        constraints = [
            models.UniqueConstraint(
                fields=("legend", "link"),
                name="unique_legend_link",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.legend} ← {self.link}"


def _validate_style_document(
    document: Any,
    *,
    profile: str,
    parameter_slugs: set[str] | None,
    styl_ignored: Sequence[str] | None,
) -> list[str]:
    """The per-profile stack on one OWNED document — inline or bound.

    Order (each stage runs only when the previous one passed, as before
    the template change): structure (``version`` 8, ``sources`` object,
    layer shapes) → no binding token left (a bound document never has
    one; an inline one must not) → parameter tokens vs. the row's links
    (``None`` skips the check: no row to compare against) → the subset
    walker for ``profile=subset`` → styl (best-effort subprocess when a
    binary is on PATH; E-codes block unless ignored, W-codes surface
    only alongside a blocking error). Returns the messages, ``[]`` when
    valid. Editor comments (``//``-prefixed keys) ride the stored
    document but never reach validators or clients — the STRIPPED
    document is validated (local import: the resolution module's env
    registry reads model settings).
    """
    from .resolution import strip_style_comments

    doc = strip_style_comments(document)
    try:
        validation.validate_style_spec(doc)
    except validation.StyleValidationError as exc:
        return [str(exc)]

    leftover = validation.unknown_binding_tokens(doc)
    if leftover:
        return [
            "Binding token(s) resolve only in style templates — a served "
            "document must take literal values: "
            + ", ".join(sorted("{{layer." + key + "}}" for key in leftover))
        ]

    if parameter_slugs is not None:
        unknown = validation.unknown_tokens(doc) - parameter_slugs
        if unknown:
            return [
                "Unknown parameter token(s): "
                + ", ".join(sorted("{{" + slug + "}}" for slug in unknown))
            ]

    if profile == MapLayer.Profile.subset:
        try:
            validation.validate_subset_style(doc)
        except validation.StyleValidationError as exc:
            return [str(exc)]

    styl_result = validation.run_styl(doc, ignored_rules=styl_ignored or ())
    if styl_result is not None and styl_result.errors:
        message = "styl: " + "; ".join(styl_result.errors)
        if styl_result.warnings:
            message += " | warnings: " + "; ".join(styl_result.warnings)
        return [message]
    return []


class MapLayer(TimeStampedModel):
    """A map layer: overlay or basemap, one row per device-tier variant.

    WEP010's phase-2 model: overlays and basemaps are the same thing at
    the style level and differ only in ``role``. Basemap-only fields
    (anchors, preview, ``is_default``, ``fallback``) and overlay-only
    fields (slot, config) are nullable.
    """

    class Role(models.TextChoices):
        basemap = "basemap", _("basemap")
        overlay = "overlay", _("overlay")
        #: A POI family's PASSIVE basemap presence — ONE full-profile
        #: layer row per family (slug ``<family>-presence``, no profile
        #: twins) composed at serve time into the basemaps linked to it
        #: (presence_layers). Zoomed-in only, mono icons in category
        #: colors, name labels from high zoom, directly below the
        #: keeper-label band. Excluded from the public layer catalog;
        #: the frontend hides the family's always-replace namespace
        #: (``wd-basemap-<family>-*``) while the interactive overlay
        #: is toggled on.
        presence = "presence", _("presence (passive basemap layer)")

    class Spec(models.TextChoices):
        low = "low", _("low (weak GPU)")
        medium = "medium", _("medium")
        high = "high", _("high (vector-capable)")

    class Profile(models.TextChoices):
        full = "full", _("full (complete MapLibre style)")
        subset = "subset", _("subset (Leaflet-class renderable)")

    #: Explicit device-tier fallback chains (map-layers-api): exact
    #: match first, then the chain, then the single remaining variant.
    #: ``medium`` degrades to the cheaper tier — a mid-tier device is
    #: never upgraded to the heaviest variant on a tie.
    SPEC_FALLBACKS: ClassVar[tuple[tuple[str, tuple[str, ...]], ...]] = (
        ("low", ("medium", "high")),
        ("medium", ("low", "high")),
        ("high", ("medium", "low")),
    )

    #: Capability preference within one tier for full-capable clients
    #: (style-profiles-subset D3): a subset document is a valid full
    #: style by construction, so it is the in-tier fallback — the tier
    #: (a device constraint) is respected before format richness.
    PROFILE_PREFERENCE: ClassVar[tuple[str, str]] = (
        Profile.full,
        Profile.subset,
    )

    slug = models.CharField(
        max_length=100,
        db_index=True,
        help_text=_(
            "Stable layer identity — shared across spec variants; groups "
            "and preferences reference the slug. Dots allowed "
            "(swisstopo layer names)."
        ),
    )
    spec = models.CharField(
        max_length=10,
        choices=Spec.choices,
        default=Spec.medium,
        db_index=True,
        help_text=_("Device tier this variant targets"),
    )
    profile = models.CharField(
        max_length=10,
        choices=Profile.choices,
        default=Profile.full,
        db_index=True,
        help_text=_(
            "Format richness of this variant's style document: 'full' "
            "is a complete MapLibre style; 'subset' is restricted to the "
            "subset whitelist — valid as a full style by construction, "
            "renderable by Leaflet-class engines."
        ),
    )
    version = models.CharField(
        max_length=16,
        blank=True,
        default="",
        help_text=_(
            "Rules this document was validated against — the maplibre "
            "style-spec release for full rows (e.g. '26.4.4'), the subset "
            "revision for subset rows (e.g. '0.1'); empty for externally "
            "authored style_url rows and REQUIRED empty on template-bound "
            "rows (the bound document's rules version is the template's). "
            "Not to be confused with the style document's internal "
            '"version": 8 field.'
        ),
    )
    styl_ignored_rules = models.JSONField(
        null=True,
        blank=True,
        help_text=_(
            "Internal validation config (never served by the API): styl "
            'rule codes to ignore for this row, e.g. ["E022"]; ["*"] '
            "skips styl entirely (external-derived styles). Template-bound "
            "rows read the template's list."
        ),
    )
    role = models.CharField(
        max_length=10,
        choices=Role.choices,
        default=Role.overlay,
        db_index=True,
        help_text=_("basemap, overlay or presence (passive basemap layer)"),
    )
    name = models.CharField(
        max_length=100,
        default="",
        blank=True,
        help_text=_("Layer name (menu label)"),
    )
    description = models.TextField(
        max_length=1000,
        default="",
        blank=True,
        help_text=_("Layer description (info sheet)"),
    )
    i18n = TranslationField(fields=("name", "description"))
    name_i18n: str
    description_i18n: str

    icon = models.ForeignKey(
        "symbols.Icon",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="map_layers",
        limit_choices_to={"is_active": True},
        verbose_name=_("Icon"),
        help_text=_(
            "Optional icon-library override for the menu icon (rendered "
            "from its mono glyph); without it the icon is the mono glyph of "
            "the layer's category (primary, then legend, then filter link)"
        ),
    )
    icon_badge = models.CharField(
        max_length=100,
        default="",
        blank=True,
        help_text=_("Optional badge icon (e.g. a country flag from the icon library)"),
    )

    slot = models.ForeignKey(
        MapSlot,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="layers",
        verbose_name=_("Slot"),
        help_text=_("Insertion slot for overlays (ignored for basemaps)"),
    )
    order = models.PositiveSmallIntegerField(
        default=0,
        db_index=True,
        help_text=_("Display/render order within the role"),
    )
    show = models.BooleanField(
        default=True,
        help_text=_("Show in the layer menu"),
    )
    is_active = models.BooleanField(
        default=True,
        db_index=True,
        help_text=_("Included in catalog and style serving"),
    )
    is_default = models.BooleanField(
        default=False,
        help_text=_("Default basemap (role=basemap only)"),
    )

    min_zoom = models.FloatField(
        null=True,
        blank=True,
        help_text=_("Layer zoom floor"),
    )
    max_zoom = models.FloatField(
        null=True,
        blank=True,
        help_text=_("Layer zoom ceiling"),
    )

    style = models.JSONField(
        null=True,
        blank=True,
        help_text=_(
            "Inline MapLibre StyleSpecification (raster/vector/geojson "
            "sources; '{{token}}' parameter nodes allowed)"
        ),
    )
    style_url = models.URLField(
        null=True,
        blank=True,
        max_length=500,
        help_text=_(
            "Externally authored style URL (MapTiler, swisstopo, "
            "OpenFreeMap); '{{env:NAME}}' tokens allowed (resolved "
            "server-side)"
        ),
    )
    style_template = models.ForeignKey(
        "MapStyleTemplate",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="bound_layers",
        verbose_name=_("Style template"),
        help_text=_(
            "Shared style document this row binds (map-style-templates): "
            "exactly one style source — style, style_url or style_template. "
            "A bound row owns no document and no rules version; its "
            "profile must equal the template's."
        ),
    )
    style_bindings = models.JSONField(
        null=True,
        blank=True,
        help_text=_(
            "Per-row values for the template's {{layer.<key>}} binding "
            "tokens — admin-only, substituted server-side, never served. "
            "Validated against the template's bindings_schema; allowed on "
            "template-bound rows only."
        ),
    )
    seed_digest = models.CharField(
        max_length=64,
        blank=True,
        default="",
        # DB default too: the PREVIOUS image (rollback) inserts layer rows
        # on this schema without knowing the column — its seed deletes and
        # re-creates `transport-stops [medium/full]` on every run, its
        # admin adds rows (review round 3, B2).
        db_default="",
        help_text=_(
            "Ownership marker written by map_seed — the digest of the "
            "seeded style content (inline style, bindings and the template "
            "the row binds); the seed overwrites the style only while the "
            "row still hashes to it. Empty = never seeded."
        ),
    )

    config = models.JSONField(
        null=True,
        blank=True,
        help_text=_(
            "Overlay config layout: filters, legend sections, links "
            "(category refs by slug)"
        ),
    )
    presence_layers = models.ManyToManyField(
        "self",
        symmetrical=False,
        blank=True,
        related_name="presence_basemaps",
        limit_choices_to={"role": "presence"},
        help_text=_(
            "Basemap rows: the presence layers (role=presence) "
            "composed into this basemap at serve time. EXPLICIT "
            "opt-in — an empty set composes nothing (raster/external "
            "basemaps stay clean); the seed wires the wodore vector "
            "basemap family."
        ),
    )
    interaction = models.JSONField(
        null=True,
        blank=True,
        help_text=_(
            "Interaction hints: clickable layer ids and behaviors (e.g. hut detail)"
        ),
    )

    coverage = models.ForeignKey(
        MapCoverage,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="layers",
        verbose_name=_("Coverage"),
        help_text=_("Clip polygon — catalog exports its bbox"),
    )
    fallback_min_zoom = models.FloatField(
        null=True,
        blank=True,
        help_text=_(
            "Below this zoom the variant hides and the fallback beneath "
            "shows (country rasters)"
        ),
    )
    fallback = models.ForeignKey(
        "self",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="fallback_layers",
        verbose_name=_("Fallback layer"),
        help_text=_("Basemap auto-switch target when this one fails"),
    )

    anchors = models.JSONField(
        null=True,
        blank=True,
        help_text=_(
            "Basemap insertion anchors for the overlay slots — one entry per "
            "slot (background, routes, places, ways), each naming the "
            "basemap layer the slot's overlays render below: "
            "{'places': {'before': 'LayerId'}, 'routes': {...}, ...}. "
            "An anchor naming a layer the style lacks drops its slot to the "
            "top of the map; raster basemaps carry none."
        ),
    )
    preview_url = models.URLField(
        null=True,
        blank=True,
        max_length=500,
        help_text=_("Preview thumbnail URL (basemap switch)"),
    )

    license = models.ForeignKey(
        "licenses.License",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="map_layers",
        verbose_name=_("License"),
        help_text=_("License under which this layer's data is used"),
    )
    legend = models.ForeignKey(
        MapLegend,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="layers",
        verbose_name=_("Legend"),
        help_text=_(
            "This variant row's legend (per-spec divergence possible; "
            "sharing one legend row across variants is the seed default)"
        ),
    )

    parameters = models.ManyToManyField(
        MapParameter,
        through="MapLayerParameter",
        related_name="layers",
        blank=True,
        verbose_name=_("Parameters"),
        help_text=_("Customization knobs referenced from the style"),
    )
    categories = models.ManyToManyField(
        "categories.Category",
        through="MapLayerCategory",
        related_name="map_layers",
        blank=True,
        verbose_name=_("Categories"),
        help_text=_("Category links powering filters and legends"),
    )
    attributions = models.ManyToManyField(
        "organizations.Organization",
        through="MapLayerAttribution",
        related_name="map_layers",
        blank=True,
        verbose_name=_("Attributions"),
        help_text=_("Required attributions (org.attribution is the payload)"),
    )

    if TYPE_CHECKING:
        # Reverse relations to the through models (typed for checkers).
        layer_parameters: QuerySet[MapLayerParameter]
        layer_categories: QuerySet[MapLayerCategory]
        layer_attributions: QuerySet[MapLayerAttribution]
        fallback_layers: QuerySet[MapLayer]
        fallback_id: int | None
        style_template_id: int | None

    class Meta:
        verbose_name = _("Map layer")
        verbose_name_plural = _("Map layers")
        ordering = ("role", "order", "slug", "spec", "profile")
        constraints = [
            models.UniqueConstraint(
                fields=("slug", "spec", "profile"),
                name="unique_slug_spec_profile_variant",
            ),
            # Exactly one style source (map-style-templates D1): inline
            # style, external style_url, or a style template. Inline and
            # bound are mutually exclusive by construction, so document
            # ownership is never ambiguous.
            models.CheckConstraint(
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
            models.CheckConstraint(
                condition=models.Q(style_template__isnull=False)
                | models.Q(style_bindings__isnull=True),
                name="bindings_require_template",
            ),
            models.CheckConstraint(
                condition=models.Q(style_template__isnull=True) | models.Q(version=""),
                name="bound_version_empty",
            ),
            models.CheckConstraint(
                condition=models.Q(role__in=["basemap", "overlay", "presence"]),
                name="%(app_label)s_%(class)s_role_valid".replace(
                    "%(app_label)s_%(class)s", "basemaps_maplayer"
                ),
            ),
            models.CheckConstraint(
                condition=models.Q(spec__in=["low", "medium", "high"]),
                name="basemaps_maplayer_spec_valid",
            ),
            models.CheckConstraint(
                condition=models.Q(profile__in=["full", "subset"]),
                name="basemaps_maplayer_profile_valid",
            ),
        ]
        indexes = [
            models.Index(fields=("role", "is_active", "order")),
        ]

    def __str__(self) -> str:
        return f"{self.slug} [{self.spec}/{self.profile}] ({self.role})"

    # ── Validation ────────────────────────────────────────────────────────

    @override
    def clean(self) -> None:
        """Full save-time validation stack (admin & factory).

        Order: style source — exactly one of inline ``style``, external
        ``style_url``, ``style_template``; bound rows: profile equal to
        the template's, ``version`` empty, ``style_bindings`` valid
        against the STORED template's schema (unknown / missing /
        mistyped / out-of-range / ``null`` where no ``null`` default)
        → the per-profile document stack on the EFFECTIVE document
        (:func:`_validate_style_document`: structure → parameter tokens
        vs. this row's links → subset walker → styl) → rules-``version``
        requirements → ``config.clustering`` shape → env-token and
        attribution checks. Raises one ``ValidationError`` carrying every
        problem, keyed by field.
        """
        super().clean()
        errors: dict[str, list[str]] = {}

        document = self._clean_style_source(errors)
        if document is not None:
            messages = _validate_style_document(
                document,
                profile=self.profile,
                parameter_slugs=self._linked_parameter_slugs(),
                styl_ignored=self.effective_styl_ignored,
            )
            if messages:
                errors.setdefault("style", []).extend(messages)

        # The rules version is the ROW's for inline documents, the
        # TEMPLATE's for bound ones (checked empty above), nobody's for
        # external URLs.
        if (
            self.style_template is None
            and self.style is not None
            and not self.version.strip()
        ):
            errors["version"] = [
                (
                    "Inline styles must record the rules version they were "
                    "validated against (style-spec release or subset revision)."
                )
            ]
        if self.version and not validation.VERSION_RE.match(self.version):
            errors.setdefault("version", []).append(
                f"Version must be dotted decimals (e.g. '26.4.4', '0.1'), "
                f"got {self.version!r}."
            )

        if isinstance(self.config, dict) and "clustering" in self.config:
            try:
                validation.validate_clustering_config(self.config["clustering"])
            except validation.StyleValidationError as exc:
                errors["config"] = [str(exc)]

        if self.style_url and validation.unknown_env_tokens(self.style_url):
            errors["style_url"] = ["Malformed env token (expected {{env:NAME}})"]

        external = self._has_external_sources()
        if external and self.pk and not self.attributions.exists():
            # NON_FIELD_ERRORS: ``attributions`` is an inline formset, not
            # a form field — the admin form rejects an error keyed to a
            # name it has no field for (ValueError → 500)
            errors[NON_FIELD_ERRORS] = [
                (
                    "Layers referencing third-party sources require at least "
                    "one attribution."
                )
            ]

        if errors:
            raise ValidationError(errors)

    def _clean_style_source(self, errors: dict[str, list[str]]) -> Any:
        """Style-source rules (map-style-templates D1/D9); the document to
        validate, or ``None`` when there is none / it cannot be bound.

        Adds to ``errors``: exactly one source (naming the conflicting or
        missing ones); bindings only on bound rows; for bound rows the
        profile match, an empty ``version`` and the schema checks on
        ``style_bindings``.
        """
        template = self.style_template
        sources = [
            name
            for name, present in (
                ("style", self.style is not None),
                ("style_url", bool(self.style_url)),
                ("style_template", template is not None),
            )
            if present
        ]
        if len(sources) != 1:
            got = ", ".join(sources) if sources else "none"
            errors["style"] = [
                (
                    "Exactly one style source is required (style, style_url or "
                    f"style_template) — got {got}."
                )
            ]
        bindings = self.style_bindings
        if template is None:
            if bindings is not None:
                errors["style_bindings"] = [
                    "Bindings are only allowed on template-bound rows."
                ]
            return self.style
        if self.profile != template.profile:
            errors["style_template"] = [
                (
                    f"Profile mismatch: the row is {self.profile!r} but the "
                    f"template is {template.profile!r}."
                )
            ]
        if self.version.strip():
            errors["version"] = [
                (
                    "Template-bound rows keep no rules version of their own — "
                    "the bound document's rules version is the template's."
                )
            ]
        messages = binding.binding_schema_errors(template.binding_schema(), bindings)
        if isinstance(bindings, dict) and "tile_extra_params" in bindings:
            # The admin path for the importance-gating hook (design D6):
            # only cluster parameters the frontend forwards on cluster clicks
            # (the seed gate runs the same rule). Local import — seed_lib
            # reads the env registry, never the models.
            from .seed_lib import tile_extra_params_problem

            problem = tile_extra_params_problem(bindings["tile_extra_params"])
            if problem is not None:
                messages = [
                    *messages,
                    f"tile_extra_params: {problem}",
                ]
        if not messages and isinstance(template.document, dict):
            # The density hooks of openspec ``poi-density-rank`` (the same
            # rule as the seed gate): the extra-fields binding against the
            # allowlist and the template's own fields, and every filter or
            # sort key that reads ``isolation_m`` tied to the field and the
            # floor. Skipped when the bindings already failed the schema
            # (the effective values would not exist).
            from .seed_lib import tile_extra_fields_binding_problems

            if not messages:
                values = binding.effective_values(
                    template.binding_schema(),
                    bindings,
                    binding.builtin_binding_values(
                        self.slug, self.min_zoom, self.max_zoom
                    ),
                )
                messages = [
                    *messages,
                    *tile_extra_fields_binding_problems(template.document, values),
                ]
        if messages:
            errors["style_bindings"] = messages
        try:
            return self.effective_style()
        except binding.BindingError as exc:
            errors.setdefault("style", []).append(f"Binding failed: {exc}")
            return None

    def _linked_parameter_slugs(self) -> set[str]:
        """Slugs of parameters linked to this layer (pending M2M safe)."""
        if self.pk is None:
            return set()
        return set(
            MapLayerParameter.objects.filter(layer_id=self.pk).values_list(
                "parameter__slug", flat=True
            )
        )

    def _has_external_sources(self) -> bool:
        """True when the layer references third-party tile/data sources.

        Reads the effective document: a bound row's sources are those of
        its bound document (of the template's, when it cannot be bound —
        the row is unservable then anyway).
        """
        if self.style_url:
            return True
        template = self.style_template
        if template is None:
            if not self.style:
                return False
            document: Any = self.style
        else:
            try:
                document = self.effective_style()
            except binding.BindingError:
                document = template.document
        return validation.has_external_sources(
            document, local_hosts=validation.local_hosts()
        )

    # ── Style template (map-style-templates D2) ──────────────────────────

    @property
    def is_bound(self) -> bool:
        """True when the row's document comes from a style template."""
        return self.style_template is not None

    def effective_style(self) -> dict[str, Any] | None:
        """The document this row serves: inline, bound, or ``None``.

        Inline rows return ``style`` as stored; template-bound rows return
        ``bind_style(template.document, effective_binding_values(self))``
        — memoized in the default cache under
        :func:`binding.bound_document_cache_key` (template pk, template
        document digest, digest of the effective binding values taken
        AFTER the schema defaults, ``BINDING_REVISION``) with the
        style-body TTL, so only the first read after an edit pays the
        walk. External rows (``style_url``) and rows without a document
        return ``None``.

        Raises :class:`binding.BindingError` when the bound document
        cannot be produced (a leftover or malformed token, a missing
        required key, ``null`` or a non-scalar inline or in a key, a key
        collision) — serve-time callers treat that exactly like an
        unresolved ``{{env:…}}`` token (api.py's serve-time guard).

        A bound result is always the caller's own object: Django's cache
        backends serialize on ``set`` and deserialize on ``get`` (LocMem
        pickles too — the default cache in every environment), so the
        memoized value is never shared and a caller that mutates the
        document cannot corrupt later reads — no extra copy needed.
        """
        template = self.style_template
        if template is None:
            return self.style if isinstance(self.style, dict) else None
        # Local imports: api.py imports this module at import time, and
        # the cache is only needed once a bound document is requested.
        from django.core.cache import cache

        from .api import STYLE_CACHE_TTL

        key = binding.bound_document_cache_key(self)
        memo = cache.get(key)
        if isinstance(memo, dict):
            return memo
        document = binding.bind_style(
            template.document, binding.effective_binding_values(self)
        )
        cache.set(key, document, timeout=STYLE_CACHE_TTL)
        return document

    @property
    def rules_version(self) -> str:
        """The rules ``version`` the SERVED document was validated against:
        the row's own for inline documents, the template's for bound ones
        (empty for external URLs)."""
        template = self.style_template
        return template.version if template is not None else self.version

    @property
    def effective_styl_ignored(self) -> list[str] | None:
        """The styl ignore list of the served document: the template's for
        bound rows, the row's own otherwise."""
        template = self.style_template
        if template is None:
            ignored = self.styl_ignored_rules
        else:
            ignored = template.styl_ignored_rules
        return list(ignored) if isinstance(ignored, (list, tuple)) else None

    def seed_state(self) -> str:
        """Derived ownership state towards ``map_seed`` (D7): ``""`` never
        seeded, ``"seeded"`` equal to the last seed's content,
        ``"customized"`` edited since (the seed then leaves the row's
        style content untouched). "detached" is a seed-run report, not
        a row state.

        The content is inline ``style``, ``style_bindings`` and WHICH
        template the row binds (:func:`binding.row_seeded_content`): a
        curator re-binding the row to another template is an edit like
        any other. The digest runs over the number-normalized form
        (:func:`binding.normalized_json`), so an admin save that merely
        turned ``5.0`` into ``5`` leaves the row *seeded*.
        """
        if not self.seed_digest:
            return ""
        current = binding.content_digest(binding.row_seeded_content(self))
        return "seeded" if current == self.seed_digest else "customized"

    def _binding_inputs(self) -> Any:
        """Template document ∪ binding values — the superset a bound
        document's strings come from, for token scans that must not fail
        when the document itself cannot be produced."""
        template = self.style_template
        if template is None:
            return self.style
        return {"template": template.document, "bindings": self.style_bindings}

    # ── Serving helpers ───────────────────────────────────────────────────

    def missing_env(self) -> set[str]:
        """Env names this layer needs that the deployment cannot resolve.

        Empty for layers without ``{{env:…}}`` tokens. A non-empty
        result means the layer cannot be served — its style or external
        ``style_url`` would leak literal tokens — so the API gates it
        out of the catalog and the style endpoint (see api.py). Reads the
        effective document; a bound row that cannot be bound is scanned
        over its inputs instead (never raises — the serve-time binding
        guard reports the binder error).
        """
        from .resolution import missing_env_names

        if self.style_template is None:
            document: Any = self.style if self.style is not None else ""
            if self.style is None:
                document = self.style_url or ""
            return missing_env_names(document)
        try:
            document = self.effective_style()
        except binding.BindingError:
            document = self._binding_inputs()
        return missing_env_names(document)

    def authored_parameter_values(self) -> dict[str, object]:
        """Authored resolution level: registry defaults + layer overrides."""
        values: dict[str, object] = {}
        links = MapLayerParameter.objects.filter(layer=self).select_related("parameter")
        for link in links:
            default = link.parameter.default
            values[link.parameter.slug] = (
                link.default_override if link.default_override is not None else default
            )
        return values

    def serve_time_parameter_values(
        self, now: datetime | None = None
    ) -> dict[str, str]:
        """Serve-time values of this layer's volatile parameters.

        The one place that knows a layer's style documents rotate on a
        clock (``Kind.is_volatile``): the serve-time default injection,
        the render-cache digest and the ``?v=`` style-version token all
        consume this, so they cannot drift apart (see api.py). Empty for
        layers without volatile parameters. ``now`` pins the clock for
        tests.
        """
        values: dict[str, str] = {}
        for link in self.layer_parameters.all():
            served = link.parameter.serve_time_value(now)
            if served is not None:
                values[link.parameter.slug] = served
        return values

    @classmethod
    def pick_variant(
        cls,
        queryset: QuerySet[MapLayer] | Sequence[MapLayer],
        spec: str | None = None,
        profile: str | None = None,
    ) -> MapLayer | None:
        """Select the variant: tier chain × capability profile.

        Tier walk (cheap-first for ``medium``): ``low → medium → high``,
        ``medium → low → high``, ``high → medium → low``. With no
        requested spec the first row serves; an unknown spec falls back
        to the single/first variant (query models reject invalid values
        before this point).

        The capability profile (style-profiles-subset D3):

        * ``None`` — today's behavior: profile-agnostic tier walk,
          preferring ``full`` when both profiles exist at a tier.
        * ``"full"`` — per tier prefer ``full`` then ``subset`` (a
          subset document is a valid full style by construction); the
          tier is respected before format richness.
        * ``"subset"`` — subset rows only, walking the same tier
          order; ``None`` when the slug has no subset variant (the
          slug is then absent from subset-resolved views).
        """
        if isinstance(queryset, QuerySet):
            layers = list(queryset.filter(is_active=True))
        else:
            layers = [layer for layer in queryset if layer.is_active]
        if profile == cls.Profile.subset:
            layers = [layer for layer in layers if layer.profile == cls.Profile.subset]
        if not layers:
            return None
        if spec is None:
            return layers[0]
        by_pair = {(layer.spec, layer.profile): layer for layer in layers}
        tiers = (spec, *dict(cls.SPEC_FALLBACKS).get(spec, ()))
        if profile == cls.Profile.full:
            for tier in tiers:
                for candidate in cls.PROFILE_PREFERENCE:
                    picked = by_pair.get((tier, candidate))
                    if picked is not None:
                        return picked
            return layers[0]
        # Profile-agnostic (today) or subset (already filtered): the
        # plain tier walk, preferring full over subset within a tier.
        by_spec: dict[str, MapLayer] = {}
        for layer in layers:
            current = by_spec.get(layer.spec)
            if current is None or (
                current.profile == cls.Profile.subset
                and layer.profile == cls.Profile.full
            ):
                by_spec[layer.spec] = layer
        for tier in tiers:
            picked = by_spec.get(tier)
            if picked is not None:
                return picked
        return layers[0]


class MapStyleTemplate(TimeStampedModel):
    """A shared style document bound by many layer rows (map-style-templates).

    Design D1: one row per ``(slug, profile)`` holds the layer GRAMMAR —
    a complete MapLibre style whose per-layer facts are ``{{layer.<key>}}``
    binding tokens — and each layer row carries its values
    (``MapLayer.style_bindings``, validated against
    ``bindings_schema``). Templates have no device-tier dimension: spec
    variants of a bound row bind the same template row. The template
    owns the bound document: its ``version`` and ``styl_ignored_rules``
    are the rules the bound documents are validated against, and a
    template still referenced by a layer cannot be deleted (PROTECT).
    Binding runs server-side at serve time (:mod:`.binding`); clients
    receive complete documents.
    """

    slug = models.CharField(
        max_length=100,
        help_text=_(
            "Template identity, e.g. 'poi-overlay' — referenced by the seed "
            "and the admin, never served (not an API field)"
        ),
    )
    profile = models.CharField(
        max_length=10,
        choices=MapLayer.Profile.choices,
        default=MapLayer.Profile.full,
        help_text=_(
            "Rendering profile of the bound documents — a layer row can "
            "only bind a template of its own profile"
        ),
    )
    name = models.CharField(
        max_length=100,
        default="",
        blank=True,
        help_text=_("Admin label (never served)"),
    )
    description = models.TextField(
        max_length=1000,
        default="",
        blank=True,
        help_text=_("Admin note (never served)"),
    )
    document = models.JSONField(
        blank=True,
        help_text=_(
            "The template — a complete MapLibre style carrying "
            "{{layer.<key>}} binding tokens, {{param}} parameter tokens "
            "and {{env:NAME}} tokens"
        ),
    )
    bindings_schema = models.JSONField(
        null=True,
        blank=True,
        help_text=_(
            "Declared binding keys: {key: {type: string|number|integer|boolean|"
            "json, default?, min?, max?, description?}} — 'optional' means 'has "
            "a default'; default null is type-less. Built-ins (slug, "
            "min_zoom, max_zoom) come from the row and cannot be declared."
        ),
    )
    version = models.CharField(
        max_length=16,
        blank=True,
        default="",
        help_text=_(
            "Rules the bound documents are validated against — the maplibre "
            "style-spec release for full (e.g. '26.4.4'), the subset "
            "revision for subset (e.g. '0.1'); reported as the rules "
            "version of every layer bound to this template"
        ),
    )
    styl_ignored_rules = models.JSONField(
        null=True,
        blank=True,
        help_text=_(
            "Internal validation config (never served): styl rule codes to "
            'ignore for the bound documents, e.g. ["E022"]; ["*"] skips '
            "styl entirely"
        ),
    )
    seed_digest = models.CharField(
        max_length=64,
        blank=True,
        default="",
        db_default="",  # as on MapLayer.seed_digest: the previous image inserts rows
        help_text=_(
            "Ownership marker written by map_seed — the digest of the "
            "seeded document and bindings schema; the seed overwrites the "
            "row only while it still hashes to it (a customized template "
            "is left untouched as a whole row). Empty = never seeded."
        ),
    )

    if TYPE_CHECKING:
        # Reverse relation (typed for checkers).
        bound_layers: QuerySet[MapLayer]

    class Meta:
        verbose_name = _("Style template")
        verbose_name_plural = _("Style templates")
        ordering = ("slug", "profile")
        constraints = [
            models.UniqueConstraint(
                fields=("slug", "profile"),
                name="unique_template_slug_profile",
            ),
            models.CheckConstraint(
                condition=models.Q(profile__in=["full", "subset"]),
                name="basemaps_mapstyletemplate_profile_valid",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.slug} [{self.profile}]"

    @override
    def save(self, *args: Any, **kwargs: Any) -> None:
        """Save, then drop the template's document-digest memo — an
        in-place edit of the document becomes part of the row here
        (:func:`binding.template_document_digest` is memoized per
        instance)."""
        super().save(*args, **kwargs)
        binding.invalidate_template_digest(self)

    @override
    def refresh_from_db(self, *args: Any, **kwargs: Any) -> None:
        super().refresh_from_db(*args, **kwargs)
        binding.invalidate_template_digest(self)

    def __setattr__(self, name: str, value: Any) -> None:
        """Assigning ``document`` drops the document-digest memo first — the
        new document may differ, and a row bound to this very instance
        must re-key on it (a template edited in memory but not yet saved
        is what ``clean()`` of its bound rows validates against)."""
        if name == "document":
            vars(self).pop(binding.TEMPLATE_DIGEST_MEMO, None)
        super().__setattr__(name, value)

    def binding_schema(self) -> dict[str, dict[str, Any]]:
        """The declared binding keys with their entries (``{}`` when none
        or malformed — validation reports the latter)."""
        schema = self.bindings_schema
        return schema if isinstance(schema, dict) else {}

    def seed_state(self) -> str:
        """Derived ownership state towards ``map_seed`` (D7): ``""`` never
        seeded, ``"seeded"`` equal to the last seed's content,
        ``"customized"`` edited since (the seed then leaves the whole row
        untouched — document, schema, version, ignore list).

        The fingerprint covers ``document`` AND ``bindings_schema``
        (:func:`binding.template_seeded_content`, shared with the seed): a
        schema-only admin edit — a default, a range — changes what the
        bound rows serve as much as a document edit, so it must read as
        customized instead of being silently reverted by the next seed.
        The digest runs over the number-normalized form
        (:func:`binding.normalized_json`): an admin save that merely turned
        ``5.0`` into ``5`` leaves the template *seeded*.
        """
        if not self.seed_digest:
            return ""
        current = binding.content_digest(
            binding.template_seeded_content(self.document, self.bindings_schema)
        )
        return "seeded" if current == self.seed_digest else "customized"

    @override
    def clean(self) -> None:
        """Save-time validation (map-style-templates D9).

        * ``document`` is a JSON object; ``bindings_schema`` is well
          formed (key grammar, no built-in declared, known types
          (``string``, ``number``, ``integer``, ``boolean``, ``json``),
          ``min``/``max`` on the numeric types ``number`` and ``integer``
          only, defaults of their type, a
          ``tile_extra_params`` default naming forwarded cluster
          parameters only) and DECLARES every non-built-in token the
          document uses.
        * ``version`` is required — it is the rules version every bound
          row reports.
        * Every bound row is checked against the schema, ignoring the
          keys the document no longer references (stale keys are pruned
          with a warning by :meth:`prune_stale_bindings`, never
          rejected), and every key the document references must still be
          provided by every bound row, directly or by default.
        * The document bound with the values of every ACTIVE bound row
          runs the full stack of this profile (:func:`_validate_style_document`
          — structure, parameter tokens vs. that row's links, subset
          walker, styl); a failure names the row.
        * With no active bound row the document bound with the schema
          defaults is validated instead; when a required key has no
          default the document validation is skipped with a warning (the
          seed re-validates against its bindings).
        """
        super().clean()
        errors: dict[str, list[str]] = {}

        document: Any = self.document
        if not isinstance(document, dict):
            errors["document"] = [
                (
                    "The template document must be a JSON object (a MapLibre "
                    "style carrying {{layer.<key>}} tokens)."
                )
            ]

        schema_messages = binding.schema_errors(self.bindings_schema)
        schema_messages.extend(self._tile_extra_params_default_problems())
        schema_messages.extend(self._tile_extra_fields_default_problems(document))
        if schema_messages:
            errors["bindings_schema"] = schema_messages

        if not self.version.strip():
            errors["version"] = [
                (
                    "Templates must record the rules version their bound "
                    "documents are validated against (style-spec release or "
                    "subset revision)."
                )
            ]
        elif not validation.VERSION_RE.match(self.version):
            errors["version"] = [
                (
                    f"Version must be dotted decimals (e.g. '26.4.4', '0.1'), "
                    f"got {self.version!r}."
                )
            ]

        if not isinstance(document, dict):
            raise ValidationError(errors)

        referenced = binding.binding_tokens(document)
        undeclared = sorted(
            referenced
            - binding.BUILTIN_BINDING_KEYS
            - binding.declared_binding_keys(self.bindings_schema)
        )
        if undeclared:
            errors["document"] = [
                "Undeclared binding key(s): "
                + ", ".join("{{layer." + key + "}}" for key in undeclared)
                + " — declare each in bindings_schema (built-ins excepted)."
            ]

        # The in-memory template is the subject: an edited schema or
        # document validates the rows against what is ABOUT to be saved,
        # not against the stored row.
        schema = self.bindings_schema
        subjects: list[tuple[MapLayer, dict[str, Any]]] = []
        for layer in self.bound_layers.all() if self.pk is not None else ():
            label = f"{layer.slug} [{layer.spec}/{layer.profile}]"
            if layer.profile != self.profile:
                errors.setdefault("document", []).append(
                    f"{label}: profile mismatch (row {layer.profile!r}, "
                    f"template {self.profile!r})."
                )
            stored = layer.style_bindings
            stale = (
                {key for key in stored if key not in referenced}
                if isinstance(stored, dict)
                else set()
            )
            for message in binding.binding_schema_errors(
                schema, stored, ignore_keys=stale
            ):
                errors.setdefault("document", []).append(f"{label}: {message}")
            if layer.is_active:
                subjects.append(
                    (
                        layer,
                        binding.effective_values(
                            schema,
                            stored,
                            binding.builtin_binding_values(
                                layer.slug, layer.min_zoom, layer.max_zoom
                            ),
                        ),
                    )
                )

        if subjects:
            for layer, values in subjects:
                label = f"{layer.slug} [{layer.spec}/{layer.profile}]"
                try:
                    bound = binding.bind_style(document, values)
                except binding.BindingError as exc:
                    errors.setdefault("document", []).append(f"{label}: {exc}")
                    continue
                for message in _validate_style_document(
                    bound,
                    profile=self.profile,
                    parameter_slugs=layer._linked_parameter_slugs(),
                    styl_ignored=self.styl_ignored_rules,
                ):
                    errors.setdefault("document", []).append(f"{label}: {message}")
        else:
            bound = self._bind_defaults(document, schema, errors)
            if bound is not None:
                for message in _validate_style_document(
                    bound,
                    profile=self.profile,
                    parameter_slugs=None,
                    styl_ignored=self.styl_ignored_rules,
                ):
                    errors.setdefault("document", []).append(message)

        if errors:
            raise ValidationError(errors)

    def _tile_extra_params_default_problems(self) -> list[str]:
        """The forwarded-cluster-params rule on the schema DEFAULT of
        ``tile_extra_params`` (design D6): a default is bound by every row
        that does not set the key, so a customized default naming a
        parameter the frontend cannot forward is rejected at save — the
        same rule ``MapLayer.clean()`` and the seed gate apply to a row's
        value."""
        entry = self.binding_schema().get("tile_extra_params")
        if not isinstance(entry, dict) or entry.get("default") is None:
            # no default (every row binds the key — MapLayer.clean() and
            # the seed gate check those values), or the type-less null
            # default (removes a whole node; an error inline, reported by
            # the binder)
            return []
        from .seed_lib import tile_extra_params_problem

        problem = tile_extra_params_problem(entry["default"])
        return [] if problem is None else [f"tile_extra_params: default — {problem}"]

    def _tile_extra_fields_default_problems(self, document: Any) -> list[str]:
        """The ``tile_extra_fields`` default (openspec ``poi-density-rank``)
        against the allowlist and the template's own ``fields`` list, plus
        the density rule on the defaults of every reader binding (a default
        filter or sort key reading ``isolation_m`` needs the default extra
        fields and the default floor) — a default is bound by every row
        that does not set the key."""
        from .seed_lib import tile_extra_fields_binding_problems

        if not isinstance(document, dict) or not isinstance(self.bindings_schema, dict):
            return []  # reported by the schema / document checks
        values = binding.effective_values(
            self.binding_schema(),
            None,
            binding.builtin_binding_values(self.slug, 0.0, 24.0),
        )
        return [
            f"{message} (the schema default)"
            for message in tile_extra_fields_binding_problems(document, values)
        ]

    def _bind_defaults(
        self, document: dict[str, Any], schema: Any, errors: dict[str, list[str]]
    ) -> dict[str, Any] | None:
        """The document bound with the schema defaults only (no layer binds
        the template yet). A required key without a default cannot be
        provided — the document validation is skipped with a warning
        instead of a rejection (design D9); any other binder error is a
        real authoring problem and is reported."""
        values = binding.effective_values(
            schema, None, binding.builtin_binding_values(self.slug, 0.0, 24.0)
        )
        try:
            return binding.bind_style(document, values)
        except binding.MissingBindingError as exc:
            logger.warning(
                "Style template %s [%s]: no active layer binds it and the "
                "defaults-only document cannot be bound (%s) — document "
                "validation skipped; the seed re-validates against its bindings.",
                self.slug,
                self.profile,
                exc,
            )
            return None
        except binding.BindingError as exc:
            errors.setdefault("document", []).append(str(exc))
            return None

    def prune_stale_bindings(self) -> set[tuple[MapLayer, str]]:
        """Delete binding keys on the bound rows that this document no
        longer references (a renamed or removed key).

        The admin's companion to :meth:`clean`, which treats stale keys as
        prunable instead of rejecting them (design D9): call it after a
        template save. Returns the pruned ``(layer, key)`` pairs; each
        affected row is saved (``modified`` moves — its bindings changed)
        and a warning names the row and the keys. Idempotent.
        """
        referenced = binding.binding_tokens(self.document)
        pruned: set[tuple[MapLayer, str]] = set()
        if self.pk is None:
            return pruned
        for layer in self.bound_layers.all():
            stored = layer.style_bindings
            if not isinstance(stored, dict):
                continue
            stale = sorted(key for key in stored if key not in referenced)
            if not stale:
                continue
            layer.style_bindings = {
                key: value for key, value in stored.items() if key in referenced
            }
            layer.save(update_fields=["style_bindings"])
            pruned.update((layer, key) for key in stale)
            logger.warning(
                "Style template %s [%s]: pruned stale binding key(s) %s from "
                "layer %s [%s/%s] — no longer referenced by the document.",
                self.slug,
                self.profile,
                ", ".join(stale),
                layer.slug,
                layer.spec,
                layer.profile,
            )
        return pruned


class MapLayerParameter(TimeStampedModel):
    """Layer ↔ parameter link with optional authored default override."""

    layer = models.ForeignKey(
        MapLayer,
        on_delete=models.CASCADE,
        related_name="layer_parameters",
        db_index=True,
    )
    parameter = models.ForeignKey(
        MapParameter,
        on_delete=models.CASCADE,
        related_name="layer_links",
        db_index=True,
    )
    default_override = models.JSONField(
        null=True,
        blank=True,
        help_text=_("Authored per-layer default (wins over registry default)"),
    )

    class Meta:
        verbose_name = _("Layer parameter")
        verbose_name_plural = _("Layer parameters")
        ordering = ("parameter__slug",)
        constraints = [
            models.UniqueConstraint(
                fields=("layer", "parameter"),
                name="unique_layer_parameter",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.layer} ← {self.parameter}"


class MapLayerCategory(TimeStampedModel):
    """Layer ↔ category link powering filters and legends."""

    class Use(models.TextChoices):
        primary = "primary", _("primary")
        filter = "filter", _("filter")
        legend = "legend", _("legend")

    layer = models.ForeignKey(
        MapLayer,
        on_delete=models.CASCADE,
        related_name="layer_categories",
        db_index=True,
    )
    category = models.ForeignKey(
        "categories.Category",
        on_delete=models.CASCADE,
        related_name="layer_links",
        db_index=True,
    )
    use = models.CharField(
        max_length=10,
        choices=Use.choices,
        default=Use.primary,
        db_index=True,
        help_text=_("What the category powers for this layer"),
    )
    order = models.PositiveSmallIntegerField(
        default=0,
        help_text=_("Order within the use group"),
    )

    class Meta:
        verbose_name = _("Layer category")
        verbose_name_plural = _("Layer categories")
        ordering = ("layer", "use", "order", "category__slug")
        constraints = [
            models.UniqueConstraint(
                fields=("layer", "category", "use"),
                name="unique_layer_category_use",
            ),
            models.CheckConstraint(
                condition=models.Q(use__in=["primary", "filter", "legend"]),
                name="basemaps_maplayercategory_use_valid",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.layer} ← {self.category} ({self.use})"


class MapLayerAttribution(TimeStampedModel):
    """Layer ↔ organization attribution link (ordered)."""

    layer = models.ForeignKey(
        MapLayer,
        on_delete=models.CASCADE,
        related_name="layer_attributions",
        db_index=True,
    )
    organization = models.ForeignKey(
        "organizations.Organization",
        on_delete=models.CASCADE,
        related_name="layer_attribution_links",
        db_index=True,
    )
    order = models.PositiveSmallIntegerField(
        default=0,
        help_text=_("Attribution display order"),
    )

    class Meta:
        verbose_name = _("Layer attribution")
        verbose_name_plural = _("Layer attributions")
        ordering = ("layer", "order", "organization__slug")
        constraints = [
            models.UniqueConstraint(
                fields=("layer", "organization"),
                name="unique_layer_attribution",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.layer} ← {self.organization}"


class TileAssetVersion(TimeStampedModel):
    """Content version of a tile-server asset group — the `?v=` source.

    Keys are stable slugs; the canonical ones written by the Martin
    watcher are ``sprites`` (hash over every probed sprite sheet's served
    bytes) and ``fonts`` (hash over one glyph range per referenced font
    stack). ``external`` entries are keyed by URL and are bumped by the
    daily verifier (or manually from the admin — the only origin where
    ``version`` is editable).

    Tile-source versions (e.g. the huts aggregate) are NOT stored here —
    they are computed at serve time (``basemaps.tile_assets``).
    """

    class Origin(models.TextChoices):
        martin_sync = "martin_sync", _("martin sync (observed bytes)")
        external = "external", _("external asset (verified / manual)")

    # CharField, not SlugField: external keys are URLs (colons, dots,
    # slashes — validate_slug would reject them).
    key = models.CharField(
        unique=True,
        max_length=200,
        help_text=_("Stable key: 'sprites', 'fonts', or the external URL"),
    )
    version = models.CharField(
        max_length=64,
        blank=True,
        default="",
        help_text=_("Short content hash; empty = not yet published"),
    )
    origin = models.CharField(
        max_length=20,
        choices=Origin.choices,
        default=Origin.martin_sync,
    )
    etag = models.CharField(
        max_length=256,
        blank=True,
        default="",
        help_text=_("External verifier: last observed ETag validator"),
    )
    last_modified = models.CharField(
        max_length=64,
        blank=True,
        default="",
        help_text=_("External verifier: last observed Last-Modified validator"),
    )
    last_checked = models.DateTimeField(
        null=True,
        blank=True,
        help_text=_("External verifier: last successful probe"),
    )

    class Meta:
        verbose_name = _("Tile asset version")
        verbose_name_plural = _("Tile asset versions")
        ordering = ("origin", "key")

    def __str__(self) -> str:
        return f"{self.key} @ {self.version or '∅'}"
