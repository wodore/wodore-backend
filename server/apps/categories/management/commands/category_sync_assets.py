"""Sync category symbols from the assets directory into the database.

Which rows a pack may write
---------------------------
``Symbol`` rows are keyed by ``(slug, style)`` and shared by every category
that resolves to that slug — ``bakery`` serves ``groceries`` and
``food_supply``, ``parking`` serves ``transport`` and ``automotive``. A row
is therefore written (uploaded, credited, colored) only from the file that
*owns* the slug:

0. ``<slug>/<style>/<slug>.svg`` — the glyph of a contract *group node* (a
   root, or a child of a map super-root such as ``amenity``) and of a kind
   under a group of the same name (``tourism/mono/tourism.svg``);
1. ``<parent>/<style>/<category slug>.svg`` — the kind's file in its group
   (``availability/mono/low.svg``; the row key may carry a parent prefix).

Several packs may ship the same row only with identical bytes (``groceries``
and ``food_supply``); different glyphs for one row abort the sync — one pack
has to own it, that is an owner decision, not a precedence rule.

Anything else — the group glyph standing in for a kind without a file of
its own, ``generic.svg`` — is *link-only*: an existing row keeps its bytes,
license and credit (``automotive.parking`` stays the transport pack's icon),
a missing row is created from that fallback with the fallback's own credit
(a credited group glyph) or the legacy stamp (``generic.svg``). Owned rows
follow their file on every run: bytes that differ from the (sanitized)
asset are uploaded — a plain sync is what brings a regenerated pack to the
database — and the credit and color from the group's ``credits.json``
(written by ``category_pack_to_assets``) are applied to the row that now
holds exactly those bytes; an owner without a credit entry resets the row
to the legacy stamp. Colors reach the owning group's node and kinds only.
Superseded files stay in storage: cached hut responses and the category
SVG redirects (1 d + 7 d stale-while-revalidate) still point at them — a
garbage-collection pass with a grace period removes them later.
``--force`` re-saves matching bytes, a no-op with content-hashed storage.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast, override

from django_admin_runner import register_command

from django.core.files.base import ContentFile
from django.core.management.base import BaseCommand, CommandError, CommandParser
from django.db import models

from server.apps.categories.credits import (
    LEGACY_LICENSE_SLUG,
    color_of,
    credit_for,
    license_of,
    license_row_fields,
    read_credits,
    symbol_attribution,
)
from server.apps.geometries.kinds import SUPER_ROOT_SLUGS
from server.apps.licenses.models import License
from server.apps.licenses.spdx import SPDX_TO_REGISTRY_SLUG, license_slug
from server.apps.symbols.models import Symbol
from server.apps.symbols.svg import sanitize_svg

if TYPE_CHECKING:
    from server.apps.categories.models import Category

#: ``Resolution.priority`` values that may write a row (own files).
_OWN_MAX_PRIORITY = 1


@dataclass(frozen=True)
class Resolution:
    """The asset file behind a category's symbol.

    Only *own* files (a kind's file in its group, a group's own glyph) are
    uploaded and credited; fallbacks are linked, never rewritten.
    """

    category: Category
    path: Path
    priority: int

    @property
    def own(self) -> bool:
        return self.priority <= _OWN_MAX_PRIORITY

    @property
    def group(self) -> str:
        """The pack directory the file lives in (``<group>/<style>/<file>``)."""
        return self.path.parent.parent.name


@register_command(group="Categories")
class Command(BaseCommand):
    help = (
        "Sync category symbols from the optimized assets directory to the "
        "database. Rows a pack owns (a kind's file in its group, a contract "
        "group's own glyph) follow their file: changed bytes are uploaded and "
        "the credit and color from <group>/credits.json applied; fallbacks are "
        "linked only. Groups without credits keep the legacy flaticon_premium "
        "stamp. A row claimed by several packs with different glyphs aborts "
        "the sync. Superseded files are left in storage for a later GC pass."
    )

    #: the repo's category assets (what ``category_pack_to_assets`` regenerates)
    default_assets: Path = Path(__file__).resolve().parent.parent.parent / "assets"

    #: set by :meth:`_get_or_create_symbol`: the owned row's stored bytes
    #: differed from the asset (a dry run reports them as would-be updates)
    _glyph_changed: bool = False

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        #: stored names a plain sync stopped referencing (left for the GC)
        self._superseded: list[str] = []

    @override
    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument(
            "--ignore",
            action="append",
            dest="ignore",
            help="Ignore categories. Format: 'slug' or 'parent.slug'. Can be used multiple times.",
        )
        parser.add_argument(
            "--styles",
            type=str,
            default="color,primitive,mono",
            help="Comma-separated list of styles to sync (default: all styles)",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Show what would be done without making changes",
        )
        parser.add_argument(
            "--force",
            action="store_true",
            help="Re-save owned symbols even when the stored bytes already match "
            "(a no-op with content-hashed storage); changed bytes are uploaded anyway",
        )
        parser.add_argument(
            "--symbol-prefix",
            type=str,
            default="auto",
            help="Symbol slug prefix: 'auto' (default), 'parent', or a custom prefix. "
            "Auto adds parent prefix for generic slugs (unknown, default, generic, etc).",
        )
        parser.add_argument(
            "--assets-dir",
            type=str,
            default=str(self.default_assets),
            help="Category assets directory (default: server/apps/categories/assets)",
        )

    @override
    def handle(self, *args: Any, **options: Any) -> None:
        from server.apps.categories.models import Category

        ignore_patterns = options.get("ignore") or []
        styles = [s.strip() for s in options["styles"].split(",") if s.strip()]
        dry_run = options.get("dry_run", False)
        force = options.get("force", False)
        symbol_prefix = options.get("symbol_prefix", "auto")
        base_path = Path(options["assets_dir"])
        verbosity = options["verbosity"]  # argparse types --verbosity as int

        valid_styles = ["color", "primitive", "mono"]
        invalid_styles = [s for s in styles if s not in valid_styles]
        if invalid_styles:
            self.stderr.write(
                self.style.ERROR(
                    f"Invalid styles: {', '.join(invalid_styles)}. "
                    f"Valid styles: {', '.join(valid_styles)}"
                )
            )
            return

        if dry_run:
            self.stdout.write(
                self.style.WARNING("DRY RUN MODE - No changes will be made")
            )

        self.stdout.write(f"Syncing category symbols for styles: {', '.join(styles)}")

        if not base_path.exists():
            self.stderr.write(
                self.style.ERROR(f"Assets directory not found: {base_path}")
            )
            return

        # License for rows without credits (everything pre-iconpack)
        legacy_license = self._legacy_license(dry_run)
        # group slug -> credits file content ({} when the group has none)
        credits_cache: dict[str, dict[str, Any]] = {}
        categories = [
            category
            for category in Category.objects.select_related("parent").order_by(
                "parent_id", "order", "slug"
            )
            if not self._should_ignore(category, ignore_patterns)
        ]

        # Phase 1 — which file does each category's symbol come from?
        expected: dict[tuple[Any, str], str] = {}
        resolutions: dict[tuple[Any, str], Resolution | None] = {}
        candidates: dict[tuple[str, str], list[Resolution]] = {}
        for category in categories:
            for style in styles:
                slug = self._get_expected_slug(category, symbol_prefix)
                expected[(category.pk, style)] = slug
                resolution = self._resolve(category, style, base_path)
                resolutions[(category.pk, style)] = resolution
                if resolution is not None and resolution.own:
                    candidates.setdefault((slug, style), []).append(resolution)
                    # load (and validate) every owned group's credits before
                    # anything is written — a broken file aborts up-front
                    self._credit_for(resolution.path, base_path, credits_cache)

        # Phase 2 — the one file that owns each row (or a loud conflict)
        canonical = self._canonical(candidates)

        stats: dict[str, int] = {
            "symbols_created": 0,
            "glyphs_updated": 0,
            "symbols_reattributed": 0,
            "colors_set": 0,
            "categories_updated": 0,
            "categories_skipped": 0,
        }
        synced_rows: set[tuple[str, str]] = set()
        recolored: set[Any] = set()

        # Phase 3 — write what the packs own, link everything else
        for category in categories:
            identifier = self._get_category_identifier(category)
            category_updated = False
            for style in styles:
                slug = expected[(category.pk, style)]
                owner = canonical.get((slug, style))
                resolution = resolutions[(category.pk, style)]
                credit = (
                    self._credit_for(owner.path, base_path, credits_cache)
                    if owner is not None
                    else None
                )
                before = Symbol.objects.filter(slug=slug, style=style).first()
                symbol = before
                touched = False

                if owner is not None and (slug, style) not in synced_rows:
                    # the pack owns this row: glyph, credit and color follow the file
                    synced_rows.add((slug, style))
                    symbol, created, credit_changed = self._sync_owned_symbol(
                        owner.path, style, slug, legacy_license, dry_run, force, credit
                    )
                    if symbol is None:
                        stats["categories_skipped"] += 1
                        continue
                    touched = True
                    if created:
                        stats["symbols_created"] += 1
                    else:
                        if self._glyph_changed:
                            stats["glyphs_updated"] += 1
                        if credit_changed:
                            # credit follows the bytes: the row now holds the asset
                            stats["symbols_reattributed"] += 1
                            self.stdout.write(
                                self.style.SUCCESS(
                                    f"  {'Would update' if dry_run else 'Updated'} credit "
                                    f"of '{slug}' ({style}): {', '.join(credit_changed)}"
                                )
                            )
                elif (
                    before is None
                    and resolution is not None
                    and (slug, style) not in synced_rows
                ):
                    # no pack owns this row: a new row gets the fallback —
                    # a credited group glyph brings its credit, generic.svg the
                    # legacy stamp
                    synced_rows.add((slug, style))
                    fallback_credit = (
                        self._credit_for(resolution.path, base_path, credits_cache)
                        if resolution.priority == 2
                        else None
                    )
                    symbol, _created = self._get_or_create_symbol(
                        resolution.path,
                        style,
                        slug,
                        legacy_license,
                        dry_run,
                        False,
                        fallback_credit,
                    )
                    if symbol is None:
                        stats["categories_skipped"] += 1
                        continue
                    touched = True
                    stats["symbols_created"] += 1

                if symbol is None:
                    stats["categories_skipped"] += 1
                    if verbosity >= 2:
                        self.stdout.write(f"    No SVG file for {identifier} ({style})")
                    continue

                # colors reach the owning group's node and kinds only
                color = (
                    color_of(credit)
                    if owner is not None
                    and credit is not None
                    and self._in_owner_group(category, owner)
                    else None
                )
                if color is not None and category.color != color:
                    if not dry_run:
                        category.color = color
                        category_updated = True
                    if category.pk not in recolored:
                        recolored.add(category.pk)
                        stats["colors_set"] += 1
                    touched = True
                    self.stdout.write(
                        self.style.SUCCESS(
                            f"  {'Would set' if dry_run else 'Set'} color of "
                            f"{identifier}: {color}"
                        )
                    )

                current = getattr(category, f"symbol_{style}")
                if current is None or current.pk != symbol.pk:
                    if not dry_run:
                        setattr(category, f"symbol_{style}", symbol)
                        category_updated = True
                    touched = True
                    self.stdout.write(
                        self.style.SUCCESS(
                            f"  {'Would link' if dry_run else 'Linked'} {identifier} "
                            f"({style}) → '{slug}'"
                        )
                    )

                if not touched:
                    stats["categories_skipped"] += 1

            if category_updated and not dry_run:
                category.save()
                stats["categories_updated"] += 1

        self.stdout.write("\n" + "=" * 60)
        self.stdout.write("Summary:")
        self.stdout.write(f"  Symbols created:       {stats['symbols_created']}")
        self.stdout.write(f"  Glyphs updated:        {stats['glyphs_updated']}")
        self.stdout.write(f"  Symbols re-attributed: {stats['symbols_reattributed']}")
        self.stdout.write(f"  Colors set:            {stats['colors_set']}")
        self.stdout.write(f"  Categories updated:    {stats['categories_updated']}")
        self.stdout.write(f"  Categories skipped:    {stats['categories_skipped']}")
        if self._superseded:
            self.stdout.write(
                self.style.WARNING(
                    f"  Superseded files kept for the GC pass: {len(self._superseded)}"
                )
            )
            if verbosity >= 2:
                for name in self._superseded:
                    self.stdout.write(f"    {name}")
        self.stdout.write("=" * 60)

    # --- resolution ---------------------------------------------------------

    @staticmethod
    def _is_group_node(category: Category) -> bool:
        """A root, or a node directly under a map super-root (``amenity``,
        ``admin``, ``natural``, ``transport``) — the level that carries a
        pack's own glyph."""
        parent = category.parent
        return parent is None or (
            parent.parent is not None and parent.slug in SUPER_ROOT_SLUGS
        )

    def _resolve(
        self, category: Category, style: str, base_path: Path
    ) -> Resolution | None:
        """The asset file behind a category's symbol, by priority:

        0 the group node's own glyph (``<slug>/<style>/<slug>.svg``), and the
          same file for a kind under a group of that name,
        1 the kind's file in its group (``<parent>/<style>/<slug>.svg`` —
          the *category* slug; the row key may add a parent prefix),
        2 the group glyph standing in for a kind, 3 ``generic.svg``
          (both link-only: never uploaded over a row).
        """
        slug = category.slug
        if self._is_group_node(category) or (
            category.parent is not None and category.parent.slug == slug
        ):
            own = base_path / slug / style / f"{slug}.svg"
            if own.is_file():
                return Resolution(category, own, 0)
        if category.parent is not None:
            kind = base_path / category.parent.slug / style / f"{slug}.svg"
            if kind.is_file():
                return Resolution(category, kind, 1)
            group = (
                base_path / category.parent.slug / style / f"{category.parent.slug}.svg"
            )
            if group.is_file():
                return Resolution(category, group, 2)
        generic = base_path / "generic" / style / "generic.svg"
        if generic.is_file():
            return Resolution(category, generic, 3)
        return None

    def _canonical(
        self, candidates: dict[tuple[str, str], list[Resolution]]
    ) -> dict[tuple[str, str], Resolution]:
        """Per row: the one owning file.

        Ties between same-priority candidates fall back on the file's group
        and name, so the choice is the same in every environment. Several
        packs may ship one row only with identical bytes; different glyphs
        for one row abort the sync — which pack wins is an owner decision.
        """
        canonical: dict[tuple[str, str], Resolution] = {}
        for (slug, style), owners in sorted(candidates.items()):
            ordered = sorted(
                owners, key=lambda res: (res.priority, res.group, res.path.name)
            )
            best = ordered[0]
            best_bytes = best.path.read_bytes()
            differing = [
                res for res in ordered[1:] if res.path.read_bytes() != best_bytes
            ]
            if differing:
                msg = (
                    f"Row '{slug}' ({style}) is claimed by several packs with "
                    "different glyphs — one pack must own it: "
                    + "; ".join(
                        f"{res.path} ({self._get_category_identifier(res.category)})"
                        for res in ordered
                    )
                )
                raise CommandError(msg)
            canonical[(slug, style)] = best
        return canonical

    def _credit_for(
        self,
        svg_path: Path,
        base_path: Path,
        credits_cache: dict[str, dict[str, Any]],
    ) -> dict[str, Any] | None:
        """Credits entry of an asset file, from its group's ``credits.json``."""
        group = svg_path.parent.parent.name
        if group not in credits_cache:
            try:
                credits_cache[group] = read_credits(base_path, group)
            except ValueError as exc:
                raise CommandError(str(exc)) from exc
        return credit_for(credits_cache[group], svg_path.stem)

    def _in_owner_group(self, category: Category, owner: Resolution) -> bool:
        """The category is the owning group's node or one of its kinds.

        A map super-root may share the group's slug (``map.transport`` and
        the ``transport`` group node) without being that group's node.
        """
        group = owner.group
        if category.parent is not None and category.parent.slug == group:
            return True
        return category.slug == group and self._is_group_node(category)

    # --- licenses -----------------------------------------------------------

    def _legacy_license(self, dry_run: bool) -> License:
        """The pre-iconpack stamp for rows whose group carries no credits."""
        license = License.objects.filter(slug=LEGACY_LICENSE_SLUG).first()
        if license:
            return license
        license = License(
            slug=LEGACY_LICENSE_SLUG,
            name="Flaticon Premium",
            url="https://www.flaticon.com",
            link="https://www.flaticon.com/legal#nav-flaticon-agreement",
            attribution_required=False,
            no_commercial=False,
            is_active=True,
        )
        if not dry_run:
            license.save()
            self.stdout.write(self.style.SUCCESS("Created Flaticon Premium license"))
        else:
            self.stdout.write("Would create Flaticon Premium license")
        return license

    def _get_or_create_license(self, license: dict[str, str], dry_run: bool) -> License:
        """``License`` row for a license entry — found by its registry slug, else created.

        Existing rows are returned untouched (curated flags win over the
        SPDX-derived defaults); a row the curated registry does not know is
        reported, so a typo in an SPDX id stays visible.
        """
        slug = license_slug(license["spdx"])
        row = License.objects.filter(slug=slug).first()
        if row is not None:
            return row
        row = License(slug=slug, **license_row_fields(license))
        note = (
            ""
            if slug in SPDX_TO_REGISTRY_SLUG.values()
            else f" (not in the curated registry: {license['spdx']})"
        )
        if not dry_run:
            row.save()
            self.stdout.write(
                self.style.WARNING(f"    Created license: {slug}{note}")
                if note
                else f"    Created license: {slug}"
            )
        else:
            self.stdout.write(f"    Would create license: {slug}{note}")
        return row

    def _set_attribution(
        self,
        symbol: Symbol,
        license: License,
        fields: dict[str, str],
        dry_run: bool,
    ) -> list[str]:
        """Bring a symbol's license and credit fields in line; returns the
        fields that differ (and are written unless ``dry_run``)."""
        changed = [
            field
            for field, value in fields.items()
            if (getattr(symbol, field) or "") != value
        ]
        # the slug identifies the row (also for the unsaved dry-run stand-in)
        if symbol.license.slug != license.slug:
            changed.insert(0, "license")
        if changed and not dry_run:
            for field, value in fields.items():
                if field in changed:
                    setattr(symbol, field, value)
            if "license" in changed:
                symbol.license = license
            symbol.save(update_fields=changed)
        return changed

    def _apply_attribution(
        self, symbol: Symbol, license: dict[str, str], dry_run: bool
    ) -> list[str]:
        """Credit the row for a license entry (the bytes it now holds)."""
        row = self._get_or_create_license(license, dry_run)
        return self._set_attribution(
            symbol, row, symbol_attribution({"license": license}), dry_run
        )

    def _reset_attribution(
        self, symbol: Symbol, license: License, dry_run: bool
    ) -> list[str]:
        """The owner carries no credit: the row must not keep a previous
        pack's — back to the legacy stamp with empty credit fields."""
        return self._set_attribution(symbol, license, symbol_attribution(None), dry_run)

    # --- symbols ------------------------------------------------------------

    @staticmethod
    def _stored_bytes(symbol: Symbol) -> bytes | None:
        """The bytes a symbol currently serves (``None`` when unreadable)."""
        try:
            if not symbol.svg_file:
                return None
            with symbol.svg_file.open("rb") as handle:
                return handle.read()
        except (OSError, ValueError):
            return None

    def _replace_file(self, symbol: Symbol, stored_name: str, content: bytes) -> None:
        """Save the new bytes first and point the row at them; the previous
        file stays in storage (recorded for the GC pass).

        The row is repointed with a query, not ``instance.save()``:
        django-cleanup's save hook deletes the previous file unconditionally
        (no reference check) and, after a ``FieldFile.save(save=True)``,
        removed the file even when the name had not changed. Cached hut
        responses and the category SVG redirects still reference the old
        name for up to a week — deleting it here would break them.
        """
        field = cast(models.FileField, Symbol.svg_file.field)
        name = field.generate_filename(symbol, stored_name)  # honors upload_to
        old_name = symbol.svg_file.name
        new_name = field.storage.save(name, ContentFile(content, name=name))
        Symbol.objects.filter(pk=symbol.pk).update(svg_file=new_name)
        symbol.svg_file.name = new_name
        if old_name and old_name != new_name and old_name not in self._superseded:
            self._superseded.append(old_name)

    def _sanitized_svg(self, svg_path: Path) -> ContentFile[bytes]:
        """SVG bytes from ``svg_path``, sanitized for Martin sprite parsing.

        The asset sources include lxml artifacts (``ns0:`` element
        prefixes, missing root ``xmlns``) that Martin's strict XML parser
        rejects — fix them once, here, so the stored bytes are canonical
        (see :mod:`server.apps.symbols.svg`). No-op for clean SVGs.
        """
        return ContentFile(sanitize_svg(svg_path.read_bytes()), name=svg_path.name)

    def _get_or_create_symbol(
        self,
        svg_path: Path,
        style: str,
        slug: str,
        license: License | None,
        dry_run: bool,
        force: bool = False,
        credit: dict[str, Any] | None = None,
    ) -> tuple[Symbol | None, bool]:
        """Get or create the Symbol for an asset file.

        ``credit`` (the file's ``credits.json`` entry) selects the ``License``
        row and fills the author/source fields. The stored bytes follow the
        file: a row whose content differs from the (sanitized) asset is
        re-uploaded — by a plain run, ``force`` only re-saves matching bytes.

        Returns:
            tuple: (symbol, created) where created is True if a new symbol was created
                   or False if an existing symbol was returned/updated
        """
        if credit is not None:
            entry_license = license_of(credit)
            if entry_license is not None:
                license = self._get_or_create_license(entry_license, dry_run)

        existing = Symbol.objects.filter(slug=slug, style=style).first()
        stored_name = f"{style}__{svg_path.name}"
        self._glyph_changed = False
        if existing is not None:
            content = sanitize_svg(svg_path.read_bytes())
            self._glyph_changed = self._stored_bytes(existing) != content
            if self._glyph_changed or force:
                if dry_run:
                    self.stdout.write(f"    Would update glyph: {slug} ({style})")
                else:
                    self._replace_file(existing, stored_name, content)
                    self.stdout.write(f"    Updated glyph: {slug} ({style})")
            return existing, False

        # Create new symbol
        new_symbol = Symbol(
            slug=slug,
            style=style,
            search_text=slug,
            license=license,
            is_active=True,
            review_status="approved",
        )
        if credit is not None:
            for field, value in symbol_attribution(credit).items():
                setattr(new_symbol, field, value)

        if not dry_run:
            try:
                new_symbol.svg_file.save(
                    stored_name, self._sanitized_svg(svg_path), save=True
                )
                self.stdout.write(f"    Created symbol: {slug} ({style})")
                return new_symbol, True
            except Exception as e:
                self.stderr.write(
                    self.style.ERROR(
                        f"    Failed to create symbol {slug} ({style}): {e}"
                    )
                )
                return None, False
        self.stdout.write(f"    Would create symbol: {slug} ({style})")
        return new_symbol, True

    def _sync_owned_symbol(
        self,
        svg_path: Path,
        style: str,
        slug: str,
        license: License,
        dry_run: bool,
        force: bool = False,
        credit: dict[str, Any] | None = None,
    ) -> tuple[Symbol | None, bool, list[str]]:
        """An owned row follows its file: the bytes first, then the credit
        that belongs to exactly those bytes — a credit entry, or the legacy
        stamp when the owner has none.

        Returns ``(symbol, created, credit fields changed)``.
        """
        symbol, created = self._get_or_create_symbol(
            svg_path, style, slug, license, dry_run, force, credit
        )
        if symbol is None:
            return symbol, created, []
        entry_license = license_of(credit)
        if entry_license is not None:
            if created:
                return symbol, created, []
            return (
                symbol,
                created,
                self._apply_attribution(symbol, entry_license, dry_run),
            )
        if created or self._glyph_changed:
            return symbol, created, self._reset_attribution(symbol, license, dry_run)
        return symbol, created, []

    # --- categories ---------------------------------------------------------

    def _should_ignore(self, category: Category, ignore_patterns: list[str]) -> bool:
        """Check if category should be ignored based on ignore patterns."""
        if not ignore_patterns:
            return False

        identifier = self._get_category_identifier(category)

        for pattern in ignore_patterns:
            # Exact match
            if identifier == pattern:
                return True
            # Parent-only match (ignore all children)
            if (
                "." not in pattern
                and category.parent
                and category.parent.slug == pattern
            ):
                return True

        return False

    def _get_category_identifier(self, category: Category) -> str:
        """Get category identifier (parent.slug or slug for root categories)."""
        if category.parent:
            return f"{category.parent.slug}.{category.slug}"
        return category.slug

    def _get_expected_slug(
        self, category: Category, symbol_prefix: str = "auto"
    ) -> str:
        """
        Get expected symbol slug for a category.

        Args:
            category: The category instance
            symbol_prefix: One of:
                - 'auto': Add parent prefix for generic slugs (unknown, default, generic, etc)
                - 'parent': Always add parent prefix
                - custom string: Use as custom prefix
                - None or '': No prefix

        """
        # Slugs that should always have parent prefix when using 'auto'
        generic_slugs = {
            "unknown",
            "default",
            "generic",
            "fallback",
            "other",
            "misc",
            "placeholder",
            "empty",
            "low",
            "medium",
            "high",
            "full",
        }

        category_slug = category.slug
        parent_slug = category.parent.slug if category.parent else None

        # Determine the prefix
        prefix = None
        if symbol_prefix == "auto":
            # Auto: add parent prefix for generic slugs or root categories
            if category_slug in generic_slugs or not category.parent:
                prefix = parent_slug
        elif symbol_prefix == "parent":
            # Always use parent prefix if parent exists
            prefix = parent_slug
        elif symbol_prefix:
            # Custom prefix
            prefix = symbol_prefix

        # Build the slug
        if prefix:
            return f"{prefix}_{category_slug}"
        return category_slug
