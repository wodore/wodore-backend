import re
from collections import defaultdict
from typing import Any, override
from xml.etree import ElementTree as ET

from colorfield.fields import ColorField
from computedfields.models import ComputedFieldsModel, computed
from descriptors import cachedclassproperty
from django_cleanup import cleanup

from modeltrans.fields import TranslationField

from django.contrib.postgres.indexes import GinIndex
from django.core.exceptions import ValidationError
from django.db import models
from django.utils.text import slugify
from django.utils.translation import gettext_lazy as _

from server.core.models import TimeStampedModel

from .managers import CategoryManager


@cleanup.ignore
class Category(ComputedFieldsModel, TimeStampedModel):
    class SeoSitemapChoices(models.TextChoices):
        """Tri-state sitemap policy: empty (None) = inherit from parent."""

        include = "include", _("include in sitemap")
        exclude = "exclude", _("exclude from sitemap")

    """
    Generic hierarchical category model.

    Can be used for:
    - Hut types (replacing HutType)
    - Place types (peaks, passes, stations, etc.)
    - Hiking grades
    - Transport types
    - Any other categorization needs

    Supports hierarchy via parent/child relationships.
    Each parent can have a default child category.
    """

    FIELDS = (
        "slug",
        "name",
        "description",
        "order",
        "symbol_color",
        "symbol_primitive",
        "symbol_mono",
        "parent",
        "default",
        "parent",
    )

    i18n = TranslationField(fields=("name", "description"))
    objects = CategoryManager()

    # Queryset annotations (not columns): `place_count` (categories API),
    # `child_count` (basemaps map_seed).
    place_count: int
    child_count: int

    # Identification
    slug = models.SlugField(
        max_length=50,
        db_index=True,
        help_text=_("Unique identifier within parent level"),
    )

    @computed(
        models.CharField(
            max_length=102,  # 50 (parent slug) + 1 (dot) + 50 (slug) + 1 (null)
            db_index=True,
            help_text=_("Full identifier path (root.slug or parent.slug)"),
        ),
        depends=[
            ("self", ["slug", "parent_id"]),
        ],
    )
    def identifier(self):
        """Generate identifier as parent.slug or root if no parent.

        Assumes parent is pre-fetched via select_related when needed.
        """
        if self.parent_id and self.parent:
            # Direct access - relies on select_related in queryset
            parent_slug = self.parent.slug
            return f"{parent_slug}.{self.slug}"
        return f"root.{self.slug}"

    # Translated fields
    name = models.CharField(
        max_length=100, blank=True, null=True, default="", help_text=_("Category name")
    )
    name_i18n: str

    description = models.TextField(
        max_length=400,
        blank=True,
        null=True,
        default="",
        help_text=_("Category description"),
    )
    description_i18n: str

    # Display and ordering
    order = models.PositiveSmallIntegerField(
        default=0,
        db_index=True,
        help_text=_("Display order (lower values appear first)"),
    )

    # Symbol references (ForeignKeys to Symbol app)
    symbol_color = models.ForeignKey(
        "symbols.Symbol",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="categories_color",
        verbose_name=_("Symbol (Color)"),
        help_text=_("Reference to color symbol from Symbols app"),
        limit_choices_to={"style": "color"},
    )

    symbol_primitive = models.ForeignKey(
        "symbols.Symbol",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="categories_primitive",
        verbose_name=_("Symbol (Primitive)"),
        help_text=_("Reference to primitive symbol from Symbols app"),
        limit_choices_to={"style": "primitive"},
    )

    symbol_mono = models.ForeignKey(
        "symbols.Symbol",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="categories_mono",
        verbose_name=_("Symbol (Monochrome)"),
        help_text=_("Reference to monochrome symbol from Symbols app"),
        limit_choices_to={"style": "mono"},
    )

    # Hierarchy
    parent = models.ForeignKey(
        "self",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="children",
        verbose_name=_("Parent"),
        help_text=_("Parent category in hierarchy"),
        db_index=True,
    )

    default = models.ForeignKey(
        "self",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="as_default_for",
        verbose_name=_("Default Child"),
        help_text=_("Default child category (used when parent has children)"),
        limit_choices_to=models.Q(parent__isnull=False),
    )

    # Status
    is_active = models.BooleanField(
        default=True,
        db_index=True,
        help_text=_("Whether this category is currently active"),
    )

    # Code-coupled vocabulary (mode.*, role.*, kind roots, uri kinds)
    # seeded from migrations: deletion is blocked (code references
    # the slugs), presentation — names, colors, symbols — stays
    # freely editable (OpenSpec geoplace-kinds-operations-graph).
    is_protected = models.BooleanField(
        default=False,
        db_index=True,
        verbose_name=_("Protected"),
        help_text=_(
            "Code-coupled vocabulary category — cannot be deleted; "
            "names, colors and symbols remain editable"
        ),
    )

    # SEO / sitemap policy for places in this category (tri-state):
    #   "include" / "exclude" decide for this category and (via
    #   inheritance) its children; empty (None) inherits the parent's
    #   value. A root category with no value defaults to exclude.
    seo_sitemap = models.CharField(
        max_length=8,
        choices=SeoSitemapChoices.choices,
        null=True,
        blank=True,
        db_index=True,
        verbose_name=_("SEO sitemap policy"),
        help_text=_(
            "Include/exclude this category's places in the sitemap; "
            "empty inherits from the parent category (roots default to exclude)."
        ),
    )

    # Color
    color = ColorField(
        verbose_name=_("Color"),
        help_text=_("theme color as hex number with #"),
        default="#4B8E43",
    )

    # Extra metadata
    extra = models.JSONField(
        default=dict,
        blank=True,
        verbose_name=_("Extra Metadata"),
        help_text=_(
            "Additional metadata as JSON. "
            "Example: {'mapcomplete_theme': 'transit', 'custom_field': 'value'}"
        ),
    )

    class Meta:
        verbose_name = _("Category")
        verbose_name_plural = _("Categories")
        ordering = ("parent__order", "order", "slug")
        indexes = (
            GinIndex(fields=["i18n"]),
            models.Index(fields=["parent", "order", "slug"]),
            models.Index(fields=["parent_id"]),  # For faster parent__slug queries
        )
        constraints = [
            models.UniqueConstraint(
                fields=["slug", "parent"], name="unique_slug_per_parent"
            ),
            models.CheckConstraint(
                condition=~models.Q(default=models.F("id")), name="default_not_self"
            ),
        ]

    def effective_seo_sitemap(self) -> str | None:
        """Resolved tri-state policy: nearest ancestor's explicit value.

        Returns ``None`` when neither this category nor any ancestor
        sets a value — callers treat that as *exclude* (root default).
        """
        node: Category | None = self
        seen: set[int] = set()
        while node is not None and node.pk not in seen:
            seen.add(node.pk)
            if node.seo_sitemap:
                return node.seo_sitemap
            node = node.parent
        return None

    def __str__(self) -> str:
        # Use identifier field (computed, no extra queries) and format it nicely
        return (
            self.identifier.replace(".", " → ")
            .replace("root → ", "")
            .replace("_", " ")
            .title()
        )

    @override
    def save(self, *args: Any, **kwargs: Any) -> None:
        """Auto-generate slug from name if not provided."""
        if not self.slug and self.name_i18n:
            self.slug = slugify(self.name_i18n)
        super().save(*args, **kwargs)

    @override
    def delete(
        self,
        using: Any = None,
        keep_parents: bool = False,
    ) -> tuple[int, dict[str, int]]:
        """Protected vocabulary cannot be deleted (names/colors stay
        editable) — code couples to these slugs
        (geoplace-kinds-operations-graph task 1.2)."""
        if getattr(self, "is_protected", False):
            msg = (
                f"Category '{self.slug}' is protected vocabulary and "
                f"cannot be deleted (deactivate it instead)."
            )
            raise ValidationError(msg)
        return super().delete(using=using, keep_parents=keep_parents)

    # Hierarchy helper methods

    def get_ancestors(self, include_self: bool = False) -> list["Category"]:
        """Get all ancestors from root to this category."""
        ancestors = []
        current = self if include_self else self.parent
        while current:
            ancestors.insert(0, current)
            current = current.parent
        return ancestors

    def get_descendants(
        self, include_self: bool = False
    ) -> models.QuerySet["Category"]:
        """Get all descendants recursively."""

        descendants_ids = []
        if include_self:
            descendants_ids.append(self.id)

        to_process = [self]
        while to_process:
            current = to_process.pop(0)
            children = list(current.children.all())
            descendants_ids.extend([c.id for c in children])
            to_process.extend(children)  # type: ignore  # argument typing drift vs stubs

        return Category.objects.filter(id__in=descendants_ids)  # type: ignore  # custom manager/queryset inference gap

    def get_root(self) -> "Category":
        """Get the root category of this hierarchy."""
        current = self
        while current.parent:
            current = current.parent
        return current

    def get_level(self) -> int:
        """Get the depth level (0 = root, 1 = first child, etc.)."""
        level = 0
        current = self.parent
        while current:
            level += 1
            current = current.parent
        return level

    def get_identifier(self) -> str:
        """
        Get the full identifier path (max 2 levels: parent.child).

        Returns:
            - "slug" for root categories
            - "parent.slug" for child categories
        """
        if self.parent:
            return f"{self.parent.slug}.{self.slug}"
        return self.slug

    def has_children(self) -> bool:
        """Check if this category has any children."""
        return self.children.exists()

    def get_default_or_self(self) -> "Category":
        """Get the default child if set, otherwise return self."""
        return self.default if self.default else self

    def extract_dominant_color_from_svg(self) -> str | None:
        """
        Extract the dominant color from the symbol SVG file.

        Prioritizes symbols in this order: detailed, simple, mono.
        Returns the most common color as hex string or None if no SVG found.
        """
        # Try to get an SVG file from symbols (in order of preference)
        symbol = self.symbol_color or self.symbol_primitive or self.symbol_mono

        if not symbol or not symbol.svg_file or not symbol.svg_file.path:
            return None

        try:
            # Read the SVG file
            with open(symbol.svg_file.path, "r", encoding="utf-8") as f:
                svg_content = f.read()

            # Parse the SVG XML
            root = ET.fromstring(svg_content)

            # Collect all colors from fill and stroke attributes
            colors = []

            # Check all elements for fill and stroke attributes
            for elem in root.iter():
                fill = elem.get("fill", "")
                stroke = elem.get("stroke", "")

                # Only add non-empty, non-black, non-white colors
                for color in [fill, stroke]:
                    if color and color not in [
                        "none",
                        "transparent",
                        "#000000",
                        "#ffffff",
                        "black",
                        "white",
                    ]:
                        # Extract hex colors
                        hex_match = re.match(
                            r"^#([A-Fa-f0-9]{6}|[A-Fa-f0-9]{3})$", color
                        )
                        if hex_match:
                            colors.append(color)

            if not colors:
                return None

            # Count color occurrences and return the most common one
            from collections import Counter

            color_counter = Counter(colors)
            dominant_color = color_counter.most_common(1)[0][0]

            return dominant_color

        except Exception:
            # If anything goes wrong (file not found, parsing error, etc.)
            return None

    def auto_set_color_from_svg(self, save: bool = True) -> bool:
        """
        Automatically set color from the dominant SVG color.

        Args:
            save: Whether to save the model after updating color

        Returns:
            True if color was updated, False otherwise
        """
        dominant_color = self.extract_dominant_color_from_svg()

        if not dominant_color:
            return False

        # Set the dominant color
        self.color = dominant_color

        if save:
            self.save(update_fields=["color"])

        return True

    # Class methods for backward compatibility with HutType

    @classmethod
    def get_default_type(cls, parent: "Category | None" = None) -> "Category":
        """
        Get the default/unknown category.

        If parent is provided and has a default child, return that.
        Otherwise return the global 'unknown' category (parent=None, slug='unknown').
        """
        if parent and parent.default:
            return parent.default
        return cls.default_type

    @cachedclassproperty
    def default_type(cls) -> "Category":
        """Returns the global 'unknown' category (parent=None, slug='unknown')."""
        obj, _created = cls.objects.get_or_create(  # type: ignore  # custom manager/queryset inference gap
            slug="unknown",
            parent=None,
            defaults={
                "name": "Unknown",
                "order": 999,
                "is_active": True,
            },
        )
        return obj

    @cachedclassproperty
    def values(cls) -> dict[str, "Category"]:
        """
        Returns a dictionary with slug: Category relationship.

        Note: Only includes root-level categories (parent=None).
        If a key is not found, the 'unknown' type is returned.

        For child categories, use get_by_slug() with parent parameter.
        """
        vals: dict[str, Category] = defaultdict(cls.get_default_type)
        vals.update(
            {cat.slug: cat for cat in cls.objects.filter(parent=None, is_active=True)}  # type: ignore  # custom manager/queryset inference gap
        )
        return vals

    @classmethod
    def get_by_slug(
        cls, slug: str, parent: "Category | None" = None, active_only: bool = True
    ) -> "Category | None":
        """
        Get a category by slug and optional parent.

        Args:
            slug: The category slug
            parent: Parent category (None for root categories)
            active_only: Only return active categories

        Returns:
            Category instance or None if not found
        """
        filters = {"slug": slug, "parent": parent}
        if active_only:
            filters["is_active"] = True  # type: ignore  # defaults dict accepts bool at runtime

        try:
            return cls.objects.get(**filters)
        except cls.DoesNotExist:
            return None
