"""
Management command to import GeoPlace data from external_geonames.

Imports enabled GeoNames features into curated GeoPlace model.
Calculates importance scores and handles deduplication.

Performance Tips:
    - Use --continue flag for subsequent imports (skips already imported, 100x faster)
    - Use --min-importance to skip less important features
    - Limit countries with -c flag to reduce dataset size
    - First import is slow due to spatial duplicate checks
    - VPS performance: Ensure PostGIS indexes exist, use --continue

Usage:
    app import_geoplaces                                    # Import from all sources (geonames, wodore)
    app import_geoplaces -s geonames                        # Import only from GeoNames
    app import_geoplaces -s wodore                          # Import only from Wodore huts
    app import_geoplaces -s geonames,wodore                 # Import from multiple sources
    app import_geoplaces --dry-run                          # Dry run to see what would be imported
    app import_geoplaces -c ch,fr                           # Limit to specific countries
    app import_geoplaces -c alps                            # Import all Alpine countries
    app import_geoplaces --update                           # Update existing places
    app import_geoplaces -l 1000                            # Import max 1000 entries (testing)
    app import_geoplaces --continue                         # Skip already imported (MUCH faster)
"""

import math
from collections.abc import Callable
from pathlib import Path
from typing import Any, override

import yaml
from django_admin_runner import register_command
from hut_services import LocationSchema

from django.conf import settings
from django.contrib.gis.db.models.functions import Distance
from django.contrib.gis.measure import D
from django.core.management.base import BaseCommand, CommandParser
from django.db import IntegrityError, transaction
from django.utils import timezone

from server.apps.categories.models import Category
from server.apps.external_geonames.management.commands._country_groups import (
    expand_countries,
)
from server.apps.external_geonames.models import Feature, GeoName
from server.apps.external_links.uri import is_web_url
from server.apps.geometries.image_response_cache import invalidate_for_place
from server.apps.geometries.kinds import anchor_category, place_domain
from server.apps.geometries.models import (
    DeletePolicy,
    GeoPlace,
    GeoPlaceCategory,
    GeoPlaceExternalLink,
    GeoPlaceImageAssociation,
    GeoPlaceSourceAssociation,
    UpdatePolicy,
)
from server.apps.geometries.schemas import (
    GeoPlaceBaseInput,
    OperationInput,
    PlaceTypeInput,
    SeasonalityInput,
    SourceInput,
)
from server.apps.huts.models import (
    Hut,
    HutImageAssociation,
    HutOrganizationAssociation,
)
from server.apps.organizations.models import Organization
from server.apps.translations.schema import TranslationSchema
from server.core import UpdateCreateStatus


@register_command(group="Geometries", timeout=21600)
class Command(BaseCommand):
    help = "Import GeoPlace data from external GeoNames"
    batch_size = 500  # Increased from 100 for better VPS performance
    default_hut_importance = 80

    @staticmethod
    def _truncate_name(name: str, max_length: int = 200) -> str:
        """
        Truncate name to max_length if necessary.

        Args:
            name: The name to truncate
            max_length: Maximum allowed length (default 200)

        Returns:
            Truncated name with ellipsis if truncated
        """
        if len(name) <= max_length:
            return name
        # Truncate and add ellipsis
        return name[: max_length - 3] + "..."

    @override
    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument(
            "-s",
            "--sources",
            type=str,
            default="geonames,wodore",
            help="Comma-separated list of sources to import from (default: all sources)",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Show what would be imported without making changes",
        )
        parser.add_argument(
            "-c",
            "--countries",
            type=str,
            help="Comma-separated country codes or group name (e.g., 'ch,de' or 'alps' for AT,CH,DE,FR,IT,LI,MC,SI)",
        )
        parser.add_argument(
            "--update",
            action="store_true",
            help="Update existing places instead of skipping them",
        )
        parser.add_argument(
            "-l",
            "--limit",
            type=int,
            default=None,
            help="Limit number of places to import (for testing)",
        )
        parser.add_argument(
            "--min-importance",
            type=int,
            default=0,
            help="Only import features with importance >= this value (0-100)",
        )
        parser.add_argument(
            "--continue",
            dest="continue_import",
            action="store_true",
            help="Continue from last imported entry (skips already imported GeoNames efficiently)",
        )
        parser.add_argument(
            "--drop",
            action="store_true",
            help="Drop all GeoPlaces from specified sources before importing (use with caution!)",
        )

    @override
    def handle(self, *args: Any, **options: Any) -> None:
        sources_str = options["sources"]
        dry_run = options["dry_run"]
        countries = (
            expand_countries(options["countries"]) if options["countries"] else None
        )
        update = options["update"]
        limit = options["limit"]
        min_importance = options["min_importance"]
        continue_import = options["continue_import"]
        drop = options["drop"]

        if dry_run:
            self.stdout.write(
                self.style.WARNING("DRY RUN MODE - No changes will be made")
            )

        # Safety check for --drop flag
        if drop and not dry_run:
            self.stdout.write(
                self.style.ERROR(
                    "\n"
                    "⚠️  WARNING: --drop flag will DELETE all GeoPlaces from the specified sources!\n"
                    "   This action cannot be undone!\n"
                )
            )
            confirmation = input('Type "DELETE" to confirm: ')
            if confirmation != "DELETE":
                self.stdout.write(self.style.ERROR("Aborted by user."))
                return

        # Parse sources
        sources = [s.strip() for s in sources_str.split(",") if s.strip()]
        valid_sources = ["geonames", "wodore"]

        # Validate sources
        invalid_sources = [s for s in sources if s not in valid_sources]
        if invalid_sources:
            self.stdout.write(
                self.style.ERROR(
                    f"Invalid source(s): {', '.join(invalid_sources)}. "
                    f"Valid options: {', '.join(valid_sources)}"
                )
            )
            return

        self.stdout.write(f"Importing from sources: {', '.join(sources)}")

        # Ensure required organizations exist for all sources
        for source in sources:
            self._ensure_organizations_exist(source, dry_run)

        # Drop existing GeoPlaces if --drop flag is set
        if drop:
            self.stdout.write(self.style.WARNING("\n" + "=" * 60))
            self.stdout.write(
                self.style.WARNING(
                    "Dropping existing GeoPlaces from specified sources..."
                )
            )
            self.stdout.write(self.style.WARNING("=" * 60 + "\n"))
            for source in sources:
                deleted_count = self._drop_places_by_source(source, dry_run)
                if not dry_run:
                    self.stdout.write(
                        self.style.SUCCESS(
                            f"Deleted {deleted_count} places from '{source}'"
                        )
                    )

        source_handlers = {
            "geonames": self._import_from_geonames,
            "wodore": self._import_from_wodore,
        }

        # Process each source
        total_created = 0
        total_updated = 0
        total_skipped = 0

        for source in sources:
            handler = source_handlers.get(source)
            if not handler:
                self.stdout.write(self.style.ERROR(f"Unknown source: {source}"))
                continue

            self.stdout.write(f"\n{'=' * 60}")
            self.stdout.write(f"Processing source: {source}")
            self.stdout.write("=" * 60)

            created, updated, skipped = handler(
                countries=countries,
                update=update,
                limit=limit,
                min_importance=min_importance,
                dry_run=dry_run,
                continue_import=continue_import,
            )

            total_created += created
            total_updated += updated
            total_skipped += skipped

        self.stdout.write(
            self.style.SUCCESS(
                f"\n{'=' * 60}\n"
                f"Total import complete:\n"
                f"  {total_created} created\n"
                f"  {total_updated} updated\n"
                f"  {total_skipped} skipped\n"
                f"{'=' * 60}"
            )
        )

    def _normalize_elevation(self, elevation: float | None) -> int | None:
        if elevation is None:
            return None
        try:
            if float(elevation) == 0:
                return None
            return int(round(float(elevation)))
        except (TypeError, ValueError):
            return None

    def _ensure_organizations_exist(self, source: str, dry_run: bool) -> None:
        """
        Ensure required organizations exist. Create them if missing.

        Strategy:
        1. Try to load from fixture file (organizations.yaml) for full details
        2. Fall back to minimal creation if fixture not found

        This allows the import to work even if the fixtures haven't been loaded yet.
        Users can later run 'app organizations --add' to load/update fixture data.
        """
        # Fallback minimal data if fixture not available
        fallback_orgs = {
            "geonames": {
                "name": "GeoNames",
                "fullname": "GeoNames",
                "url": "https://www.geonames.org",
                "attribution": "(C) GeoNames",
            },
            "wodore": {
                "name": "Wodore",
                "fullname": "Wodore",
                "url": "https://wodore.com",
            },
        }

        slug = source
        try:
            Organization.objects.get(slug=slug)
            self.stdout.write(f"Organization '{slug}' already exists")
            return
        except Organization.DoesNotExist:
            pass  # Need to create it

        # Try to load from fixture first
        fixture_path = (
            Path(__file__).parent.parent.parent
            / "organizations"
            / "fixtures"
            / "organizations.yaml"
        )

        org_data: dict[str, Any] | None = None
        if fixture_path.exists():
            try:
                with open(fixture_path) as f:
                    fixtures = yaml.safe_load(f)
                for item in fixtures:
                    if item.get("model") == "organizations.organization":
                        if item.get("fields", {}).get("slug") == slug:
                            # Remove pk to avoid conflicts, let Django auto-generate
                            fields = item["fields"].copy()
                            fields.pop("id", None)
                            org_data = fields
                            self.stdout.write(f"Found '{slug}' in fixture file")
                            break
            except Exception as e:
                self.stdout.write(
                    self.style.WARNING(f"Could not load fixture file: {e}")
                )

        # Fall back to minimal data if not in fixture
        if not org_data:
            org_data = fallback_orgs.get(slug, {})
            org_data["slug"] = slug
            org_data["is_active"] = True  # type: ignore  # defaults dict accepts bool at runtime
            org_data["is_public"] = False  # type: ignore  # defaults dict accepts bool at runtime
            self.stdout.write(f"Using minimal data for '{slug}' (not in fixture)")

        if dry_run:
            self.stdout.write(
                self.style.WARNING(f"[DRY RUN] Would create organization: {slug}")
            )
        else:
            Organization.objects.create(**org_data)
            self.stdout.write(
                self.style.SUCCESS(
                    f"Created organization '{slug}' "
                    f"(run 'app organizations --add' to load/update full fixture details)"
                )
            )

    def _import_from_geonames(
        self,
        countries: list[str] | None,
        update: bool,
        limit: int | None,
        min_importance: int,
        dry_run: bool,
        continue_import: bool = False,
    ) -> tuple[int, int, int]:
        """Import from external_geonames GeoName model.

        Args:
            countries: Filter by country codes
            update: Update existing places
            limit: Limit number of imports
            min_importance: Minimum importance score
            dry_run: Show what would be done without making changes
            continue_import: Skip already imported GeoNames efficiently
        """

        # Get enabled features with categories assigned
        enabled_features = list(
            Feature.objects.filter(
                is_enabled=True,
                category__isnull=False,
            ).select_related("category", "category__parent")
        )

        if not enabled_features:
            self.stdout.write(
                self.style.WARNING(
                    "No enabled features with categories found. "
                    "Please enable features and assign categories in admin."
                )
            )
            return 0, 0, 0

        self.stdout.write(
            f"Found {len(enabled_features)} enabled features with categories assigned:"
        )
        for feature in enabled_features:
            self.stdout.write(
                f"  - {feature.id}: {feature.name} → {feature.category.get_identifier()} (importance: {feature.importance})"
            )

        # Build query for GeoNames to import
        feature_ids = [f.id for f in enabled_features]
        queryset = GeoName.objects.filter(
            feature_id__in=feature_ids,
            is_deleted=False,
        ).select_related("feature", "feature__category")

        # Filter by countries if specified
        if countries:
            queryset = queryset.filter(country_code__in=countries)
            self.stdout.write(f"\nFiltering to countries: {', '.join(countries)}")

        # Apply limit for testing
        if limit:
            queryset = queryset[:limit]
            self.stdout.write(f"Limiting to {limit} records")

        # Efficient skip: get all already imported GeoName IDs in one query
        imported_geoname_ids = set()
        if continue_import:
            self.stdout.write(
                self.style.NOTICE(
                    "Continue mode: Fetching already imported GeoNames..."
                )
            )
            imported_geoname_ids = set(
                GeoPlace.objects.filter(
                    source_associations__organization__slug="geonames",
                    source_associations__source_id__isnull=False,
                ).values_list("source_associations__source_id", flat=True)
            )
            self.stdout.write(
                f"Found {len(imported_geoname_ids)} already imported GeoNames"
            )
            # Exclude already imported from queryset
            if imported_geoname_ids:
                queryset = queryset.exclude(geoname_id__in=imported_geoname_ids)
                self.stdout.write(
                    self.style.SUCCESS(
                        f"Excluding {len(imported_geoname_ids)} already imported from queryset"
                    )
                )
            else:
                self.stdout.write(
                    self.style.WARNING(
                        "No imported GeoNames found - this will import everything!"
                    )
                )

        total_count = queryset.count()
        self.stdout.write(f"\nProcessing {total_count} GeoName records...")

        created_count = 0
        updated_count = 0
        skipped_count = 0

        # Process in batches
        processed = 0
        for geoname in queryset.iterator(chunk_size=self.batch_size):
            processed += 1

            # Calculate importance for this place
            importance = self._calculate_importance(geoname)

            # Skip if below minimum importance
            if importance < min_importance:
                skipped_count += 1
                continue

            # Check for duplicate (proximity + name similarity)
            # Skip this check in continue_import mode since we already excluded imported IDs
            existing_place = None if continue_import else self._find_duplicate(geoname)

            if existing_place and not update:
                skipped_count += 1
                if processed % self.batch_size == 0:
                    self.stdout.write(
                        f"  Processed {processed}/{total_count} (skipped existing: {existing_place.name_i18n})"
                    )
                continue

            # Create or update place
            if dry_run:
                if existing_place:
                    self.stdout.write(
                        f"  [DRY RUN] Would update: {geoname.name} ({geoname.feature_id})"
                    )
                    updated_count += 1
                else:
                    self.stdout.write(
                        f"  [DRY RUN] Would create: {geoname.name} ({geoname.feature_id}, importance={importance})"
                    )
                    created_count += 1
            else:
                if existing_place:
                    if update:
                        # Update existing place (only if changed)
                        was_updated = self._update_place(
                            existing_place, geoname, importance
                        )
                        if was_updated:
                            updated_count += 1
                        else:
                            skipped_count += 1
                    else:
                        # Skip existing place
                        skipped_count += 1
                else:
                    # Create new place
                    try:
                        self._create_place(geoname, importance)
                        created_count += 1
                    except Exception as e:
                        # If creation fails (e.g., race condition), try to find
                        # and update — but only when a duplicate exists and
                        # updates are enabled; otherwise re-raise.
                        existing_place = self._find_duplicate(geoname)
                        if not existing_place:
                            raise e
                        if not update:
                            raise e
                        was_updated = self._update_place(
                            existing_place, geoname, importance
                        )
                        if was_updated:
                            updated_count += 1
                        else:
                            skipped_count += 1

            if processed % self.batch_size == 0:
                self.stdout.write(
                    f"  Processed {processed}/{total_count} ({created_count} created, {updated_count} updated, {skipped_count} skipped)"
                )

        return created_count, updated_count, skipped_count

    def _import_from_wodore(
        self,
        countries: list[str] | None,
        update: bool,
        limit: int | None,
        min_importance: int,
        dry_run: bool,
        continue_import: bool = False,
    ) -> tuple[int, int, int]:
        """Import from huts into GeoPlace (schema path).

        OpenSpec ``geoplace-capacity-and-types-via-categories`` task
        2.2: every active Hut rides ``GeoPlace.update_or_create`` —
        category from ``hut_type_open``, season classifier from
        ``hut_type_closed`` (mapping above), capacities in association
        ``extra``. The owner party keeps riding ``_ensure_hut_party``
        (``merge_owner`` dedups by owner slug — the schema party path
        would dedup by name and duplicate existing merged parties).
        Re-imports respect the protected-fields policy (AUTO_PROTECT).
        Around the schema write, four parity steps run per hut (each
        idempotent, each isolated — a failing step is reported and the run
        continues): the description translations ride the input (a language
        edited in the admin stays protected); the hut's listing
        organizations become place sources (the hut sheet's source links);
        the website URL becomes a ``uri.website`` place link (reconciled
        when the hut's URL changes); the hut's images are linked to the
        place (the same ``Image`` rows).

        Args:
            countries: Filter by country codes
            update: Update existing places
            limit: Limit number of imports
            min_importance: Minimum importance score
            dry_run: Show what would be done without making changes
            continue_import: Not used for wodore source (kept for signature compatibility)
        """
        queryset = Hut.objects.filter(is_active=True).select_related(
            "hut_type_open", "hut_type_closed", "hut_owner"
        )

        if countries:
            queryset = queryset.filter(country_field__in=[c.upper() for c in countries])
            self.stdout.write(f"\nFiltering to countries: {', '.join(countries)}")

        if limit:
            queryset = queryset[:limit]
            self.stdout.write(f"Limiting to {limit} records")

        total_count = queryset.count()
        self.stdout.write(f"\nProcessing {total_count} huts...")

        created_count = 0
        updated_count = 0
        skipped_count = 0
        failed_count = 0
        processed = 0

        from server.apps.geometries.kinds import contract_cache

        with contract_cache():
            for hut in queryset.iterator(chunk_size=self.batch_size):
                processed += 1
                importance = self._calculate_hut_importance(hut)

                if importance < min_importance:
                    skipped_count += 1
                    continue

                existing_place = self._find_place_by_source("wodore", hut.slug)

                # ``--continue`` skips already-imported places even with
                # ``--update`` (same semantics as the geonames handler).
                if existing_place and (not update or continue_import):
                    skipped_count += 1
                    if processed % self.batch_size == 0:
                        self.stdout.write(
                            f"  Processed {processed}/{total_count} (skipped existing: {existing_place.name_i18n})"
                        )
                    continue

                if dry_run:
                    if existing_place:
                        self.stdout.write(
                            f"  [DRY RUN] Would update: {hut.name} ({hut.slug})"
                        )
                        updated_count += 1
                    else:
                        self.stdout.write(
                            f"  [DRY RUN] Would create: {hut.name} ({hut.slug}, importance={importance})"
                        )
                        created_count += 1
                    continue

                schema = self._hut_to_place_input(hut, importance)
                with transaction.atomic():
                    place, status = GeoPlace.update_or_create(
                        schema=schema,
                        from_source=SourceInput(slug="wodore", source_id=hut.slug),
                    )
                    # A ``protected`` wodore source owns none of the place's
                    # fields — the parity steps included.
                    if not self._source_is_protected(place):
                        failed_count += self._run_parity_steps(place, hut)

                if status == UpdateCreateStatus.created:
                    created_count += 1
                elif status == UpdateCreateStatus.updated:
                    updated_count += 1
                else:
                    skipped_count += 1

                if processed % self.batch_size == 0:
                    self.stdout.write(
                        f"  Processed {processed}/{total_count} ({created_count} created, {updated_count} updated, {skipped_count} skipped)"
                    )

        if failed_count:
            self.stdout.write(
                self.style.WARNING(
                    f"  {failed_count} parity step(s) failed — see the warnings above"
                )
            )

        return created_count, updated_count, skipped_count

    @staticmethod
    def _hut_seasonality(hut: Hut) -> SeasonalityInput | None:
        """``open_monthly`` fuzzy values → monthly standard share.

        Unknown/unmapped statuses stay absent (NULL); the fuzzy map
        is design D4 (yes=100 … no=0).
        """
        from server.apps.geometries.models import FUZZY_MONTH_SHARE

        open_monthly: dict[str, Any] = hut.open_monthly or {}
        months: dict[int, int | None] = {}
        for month in range(1, 13):
            status = open_monthly.get(f"month_{month:02d}")
            share = FUZZY_MONTH_SHARE.get(str(status)) if status is not None else None
            if share is not None:
                months[month] = share
        return SeasonalityInput(months=months) if months else None

    def _hut_to_place_input(self, hut: Hut, importance: int) -> GeoPlaceBaseInput:
        """Build the geoplace schema input for a hut (tasks 2.3/2.4).

        Associations are pure classification (category × mode); typed
        facts ride ``operations`` (capacity per mode) and
        ``seasonality`` (open_monthly fuzzy map). The reduced mode
        exists when a reduced fact is published — a closed type
        (unknown included), a closed capacity, or months below 100;
        without a known closed type the reduced category resolves to
        ``accommodation.unknown`` (PO-confirmed, design D4). Scope:
        the wodore handler only — geonames writes neither.
        """
        seasonality = self._hut_seasonality(hut)
        months_below_100 = any(
            share is not None and share < 100
            for share in (seasonality.months.values() if seasonality else [])
        )

        closed = hut.hut_type_closed
        known_reduced = closed is not None and closed.slug != "unknown"
        reduced_fact = (
            closed is not None or hut.capacity_closed is not None or months_below_100
        )

        place_types: list[str | PlaceTypeInput] = []
        operations: list[OperationInput] = []
        if hut.hut_type_open is not None:
            place_types.append(
                PlaceTypeInput(
                    identifier=hut.hut_type_open.identifier,
                    classifier="mode.standard",
                )
            )
            operations.append(
                OperationInput(mode="mode.standard", capacity=hut.capacity_open)
            )
        if known_reduced:
            place_types.append(
                PlaceTypeInput(
                    identifier=closed.identifier,  # type: ignore[union-attr]  # known_reduced guards
                    classifier="mode.reduced",
                )
            )
        elif reduced_fact:
            # No known closed type — the reduced mode resolves to the
            # accommodation default/unknown category (design D4).
            # get_or_create under accommodation (HutTypeHelper may
            # return a root-level category — kind guard rejects it).
            # accommodation lives under the amenity super-root in the
            # map tree (identifier amenity.accommodation) — the
            # parentless lookup misses (task 2.5).
            accommodation_parent = (
                Category.objects.filter(identifier="amenity.accommodation").first()
                or Category.objects.filter(slug="accommodation").first()
            )
            if accommodation_parent is not None:
                unknown_type, _created = Category.objects.get_or_create(
                    slug="unknown",
                    parent=accommodation_parent,
                    defaults={"name": "Unbekannt"},
                )
                place_types.append(
                    PlaceTypeInput(
                        identifier=unknown_type.identifier,
                        classifier="mode.reduced",
                    )
                )
        if reduced_fact or known_reduced:
            operations.append(
                OperationInput(mode="mode.reduced", capacity=hut.capacity_closed)
            )

        return GeoPlaceBaseInput(
            name=hut.name,
            location=LocationSchema(lon=hut.location.x, lat=hut.location.y),
            elevation=self._normalize_elevation(hut.elevation),  # type: ignore  # argument typing drift vs stubs
            country_code=str(hut.country_field),
            importance=importance,
            description=self._hut_description(hut),
            is_active=hut.is_active,
            is_public=hut.is_public,
            place_type_identifiers=place_types,
            operations=operations,
            # Orphaned seasonality guard (review P1): without a place
            # type there is no kind anchor — the seasonality contract
            # gate would reject the write.
            seasonality=seasonality if place_types else None,
        )

    def _calculate_hut_importance(self, _hut: Hut) -> int:
        return self.default_hut_importance

    def _find_place_by_source(self, source: str, source_id: str) -> GeoPlace | None:
        """
        Find existing GeoPlace by source organization and source_id.

        Performance: Uses indexed fields (source_id, organization.slug) for fast lookup.
        """
        return (
            GeoPlace.objects.filter(
                source_associations__organization__slug=source,
                source_associations__source_id=source_id,
            )
            .order_by("id")
            .first()
        )

    def _drop_places_by_source(self, source: str, dry_run: bool) -> int:
        """
        Drop all GeoPlaces from a specific source.

        Args:
            source: Source organization slug (e.g., 'geonames', 'wodore')
            dry_run: If True, only count without deleting

        Returns:
            Number of places deleted
        """
        # Count places to be deleted
        places_to_delete = GeoPlace.objects.filter(
            source_associations__organization__slug=source
        )
        count = places_to_delete.count()

        if dry_run:
            self.stdout.write(
                self.style.WARNING(
                    f"[DRY RUN] Would delete {count} places from '{source}'"
                )
            )
            return count

        # Delete all places (cascade will handle associations)
        places_to_delete.delete()
        return count

    def _calculate_importance(self, geoname: GeoName) -> int:
        """
        Calculate importance score for a place based on feature type and attributes.

        Returns a score from 0-100 where:
        - Base score comes from feature importance
        - Population adds bonus (log scale)
        - Special feature codes get bonuses
        """
        # Start with feature's base importance
        importance = geoname.feature.importance

        # Population bonus (log scale, max +20)
        if geoname.population and geoname.population > 0:
            pop_bonus = min(math.log10(geoname.population) * 2, 20)
            importance += pop_bonus

        # Feature code bonuses (from proposal)
        feature_bonuses = {
            "P.PPLC": 20,  # Capital city
            "P.PPLA": 10,  # First-order admin seat
            "P.PPLA2": 5,  # Second-order admin
            "S.RSTN": 5,  # Train station
            "H.GLCR": 5,  # Glacier
            "H.FLLS": 5,  # Waterfall
        }
        importance += feature_bonuses.get(geoname.feature.feature_code, 0)

        # Cap at 100
        return min(math.floor(importance), 100)

    def _find_duplicate(self, geoname: GeoName) -> GeoPlace | None:
        """
        Find existing GeoPlace that matches this GeoName.

        Uses location proximity (within 30m) and same category.
        Returns first match or None.

        Performance: This uses a spatial query which can be slow on VPS.
        Consider using --continue flag to skip this check for already imported entries.
        """
        # Search for places within 30m with same category
        return (
            GeoPlace.objects.filter(
                location__distance_lte=(geoname.location, D(m=30)),
                categories=geoname.feature.category,
            )
            .annotate(distance=Distance("location", geoname.location))
            .order_by("distance")
            .first()
        )

    def _create_place(self, geoname: GeoName, importance: int) -> GeoPlace:
        """Create a new GeoPlace from GeoName data with source association."""
        place = GeoPlace.create_with_source(
            source="geonames",
            source_id=str(geoname.geoname_id),
            name=self._truncate_name(geoname.name),
            location=geoname.location,
            elevation=self._normalize_elevation(geoname.elevation),
            country_code=geoname.country_code,
            importance=importance,
            is_active=True,
            is_public=True,  # Can be changed manually later
            is_modified=False,
        )
        place.categories.add(geoname.feature.category)
        # m2m .add() writes through bulk_create — no post_save fires,
        # so the rederive receiver (models/_associations.py) never
        # runs on this path; derive explicitly (Opus review #3).
        # Associations (not bare categories): the anchor rule is
        # classifier-aware (mode.standard first) — geonames rows
        # carry NULL classifiers, so the order/slug fallback applies.
        associations = list(
            GeoPlaceCategory.objects.filter(geo_place=place).select_related(
                "category", "classifier"
            )
        )
        place.kind = anchor_category(associations)
        place.domain = place_domain(associations)
        place.save(update_fields=["kind", "domain", "modified"])
        return place

    def _update_place(self, place: GeoPlace, geoname: GeoName, importance: int) -> bool:
        """
        Update an existing GeoPlace with GeoName data.

        Returns True if the place was updated, False if no changes needed.
        """
        # Only update if not manually modified
        if place.is_modified:
            return False

        # Ensure source association exists
        place.add_source(source="geonames", source_id=str(geoname.geoname_id))

        # Check if any fields actually changed
        changed = False
        update_fields = ["name", "location", "elevation", "importance", "modified"]
        truncated_name = self._truncate_name(geoname.name)
        if place.name != truncated_name:
            place.name = truncated_name
            changed = True
        if place.location != geoname.location:
            place.location = geoname.location
            changed = True
        new_elevation = self._normalize_elevation(geoname.elevation)
        if place.elevation != new_elevation:
            place.elevation = new_elevation
            changed = True
        if place.importance != importance:
            place.importance = importance
            changed = True
        if (
            geoname.feature.category
            and not place.categories.filter(id=geoname.feature.category_id).exists()
        ):
            place.categories.add(geoname.feature.category)
            # same signal gap as _create_place (Opus review #3): .add()
            # never fires the receiver — derive the anchor explicitly
            # (associations: classifier-aware rule, NULL for geonames)
            associations = list(
                GeoPlaceCategory.objects.filter(geo_place=place).select_related(
                    "category", "classifier"
                )
            )
            place.kind = anchor_category(associations)
            place.domain = place_domain(associations)
            update_fields += ["kind", "domain"]
            changed = True

        if changed:
            place.save(update_fields=update_fields)
            return True
        return False

    def _ensure_hut_party(self, place: GeoPlace, hut: Hut) -> None:
        """Write the hut's owning/operating party as a role.operator
        association (OpenSpec geoplace-parties task 3.2).

        Idempotent: get_or_create on both the merged party and the
        association. Owners are merged into parties on the fly so the
        import works with or without a prior ``import_parties`` run.
        """
        from server.apps.categories.models import Category
        from server.apps.geometries.models import GeoPlaceParty
        from server.apps.parties.services import merge_owner

        if not hut.hut_owner:
            return

        role = getattr(self, "_operator_role", None)
        if role is None:
            role = Category.objects.get(identifier="role.operator")
            self._operator_role = role  # type: ignore[attr-defined]  # per-run cache

        party, _created, _linked = merge_owner(hut.hut_owner)
        GeoPlaceParty.objects.get_or_create(geo_place=place, party=party, role=role)

    def _run_parity_steps(self, place: GeoPlace, hut: Hut) -> int:
        """Run the parity steps for one hut; return the number of failures.

        Each step is isolated: a failed step is rolled back to its own
        savepoint, reported with the hut slug, and the run continues —
        one bad hut row must never stop an import (``Hut.url`` is only
        form-validated; a model validation error would otherwise abort
        the loop and leave every later hut unwritten).
        """
        steps: tuple[Callable[[GeoPlace, Hut], None], ...] = (
            self._ensure_hut_party,
            self._carry_hut_sources,
            self._ensure_hut_links,
            self._mirror_hut_images,
        )
        failed = 0
        for step in steps:
            with transaction.atomic():  # savepoint inside the hut's transaction
                try:
                    step(place, hut)
                except Exception as exc:  # reported, never fatal
                    failed += 1
                    self.stdout.write(
                        self.style.WARNING(
                            f"  {hut.slug}: {step.__name__.removeprefix('_')}"
                            f" failed: {exc!r}"
                        )
                    )
        return failed

    @staticmethod
    def _source_is_protected(place: GeoPlace) -> bool:
        """Whether the place's ``wodore`` source is marked ``protected``.

        The schema path refuses every field of such a record; the parity
        steps (party, link, images) follow the same policy.
        """
        return GeoPlaceSourceAssociation.objects.filter(
            geo_place=place,
            organization__slug="wodore",
            update_policy=UpdatePolicy.PROTECTED,
        ).exists()

    def _wodore_organization(self) -> Organization | None:
        """The ``wodore`` source organization — provenance for links."""
        organization = getattr(self, "_wodore_org", None)
        if organization is None:
            organization = Organization.objects.filter(slug="wodore").first()
            self._wodore_org = organization  # type: ignore[attr-defined]  # per-run cache
        return organization

    @staticmethod
    def _hut_description(hut: Hut) -> TranslationSchema | None:
        """Hut description translations → the place description.

        modeltrans keeps the default language in the base field
        (``Hut.description``) and every other language in ``Hut.i18n`` as
        ``description_<lang>``. Languages without text stay unset, so a
        re-import never blanks a translation (the schema path writes only
        the languages it is given — a language edited in the admin stays
        protected through ``protected_fields``).
        """
        i18n = hut.i18n or {}
        texts: dict[str, str] = {}
        for code in settings.LANGUAGE_CODES:
            raw = (
                (hut.description if code == settings.LANGUAGE_CODE else "")
                or i18n.get(f"description_{code}")
                or ""
            )
            if raw.strip():
                texts[code] = raw.strip()
        return TranslationSchema(**texts) if texts else None

    def _carry_hut_sources(self, place: GeoPlace, hut: Hut) -> None:
        """Carry the hut's listing organizations to the place (source links).

        Every ``HutOrganizationAssociation`` with a source id (Alpsonline,
        SAC, Refuges.info, OpenStreetMap, …) becomes a place source
        association stamped ``extra.carried_from = "hut"``, so
        ``sources[]`` carries the organization's link to the place — the
        hut sheet's source buttons. A stamped row follows a corrected
        hut id/props; the import's own ``wodore`` identity row and an
        association another importer or an admin owns are never touched.
        An id another place already claims is skipped with a warning
        (unique organization + source id).

        The rows are created with ``update_policy=protected`` /
        ``delete_policy=keep``. What that guarantees today: an importer
        that resolves a place through ``GeoPlace.update_or_create`` leaves
        its fields alone. It does NOT bind the OSM importer's bulk (PBF),
        cleanup, diff-delete and ``--drop`` paths (they check no policy)
        — harmless today because hut ids (``<id>`` + ``props.osm_type``)
        and importer ids (``node/<id>``) never match. Additive: a source
        dropped from the hut stays on the place.
        """
        existing = {
            row.organization_id: row
            for row in GeoPlaceSourceAssociation.objects.filter(geo_place=place)
        }
        hut_sources = HutOrganizationAssociation.objects.filter(hut=hut).select_related(
            "organization"
        )
        for ref in hut_sources:
            organization = ref.organization
            if organization.slug == "wodore" or not ref.source_id:
                continue
            row = existing.get(organization.pk)
            if row is not None:
                if (row.extra or {}).get("carried_from") != "hut":
                    continue  # another importer's or an admin's row
                if row.source_id == ref.source_id and (row.source_props or {}) == (
                    ref.props or {}
                ):
                    continue
                try:
                    with transaction.atomic():
                        row.source_id = ref.source_id
                        row.source_props = ref.props or {}
                        row.save(
                            update_fields=["source_id", "source_props", "modified"]
                        )
                except IntegrityError:
                    self._warn_claimed(hut, organization, ref.source_id)
                continue
            try:
                with transaction.atomic():
                    GeoPlaceSourceAssociation.objects.create(
                        geo_place=place,
                        organization=organization,
                        source_id=ref.source_id,
                        source_props=ref.props or {},
                        extra={"carried_from": "hut"},
                        update_policy=UpdatePolicy.PROTECTED.value,
                        delete_policy=DeletePolicy.KEEP.value,
                    )
            except IntegrityError:
                self._warn_claimed(hut, organization, ref.source_id)

    def _warn_claimed(
        self, hut: Hut, organization: Organization, source_id: str
    ) -> None:
        self.stdout.write(
            self.style.WARNING(
                f"  {hut.slug}: source {organization.slug}/{source_id}"
                " skipped — another place already claims that id"
            )
        )

    def _ensure_hut_links(self, place: GeoPlace, hut: Hut) -> None:
        """Attach the hut's website to the place as a ``uri.website`` link.

        Idempotent and reconciled: one ``ExternalLink`` per URL (a shared
        entity), one ``GeoPlaceExternalLink`` per (place, link). When the
        hut's URL changes, the link this import attached for the previous
        URL is removed again (provenance: the ``wodore`` source on the
        link) — links from other sources stay. Hand-curated links are
        shielded: ``"links"`` in the place's ``protected_fields`` skips the
        step entirely (same rule as the OSM importer). No network I/O: the
        health check is skipped and the URI kind follows the URL on save.

        ``Hut.url`` is only form-validated, so bare hosts
        (``www.example.ch``) are normalized to ``https://`` and anything
        that is not a web URL is skipped with a warning —
        ``ExternalLink.save`` rejects a URL without a scheme, which must
        never abort the run. An existing link with the same URL is reused
        whatever its review state: a retired URL stays retired (not
        served).
        """
        if "links" in (place.protected_fields or []):
            return

        from server.apps.external_links.models import ExternalLink

        url = (hut.url or "").strip()
        if url and not is_web_url(url):
            if ":" in url:
                self.stdout.write(
                    self.style.WARNING(
                        f"  {hut.slug}: website link skipped ({url!r} is not a web URL)"
                    )
                )
                url = ""
            else:
                url = f"https://{url}"  # legacy row: a bare host

        link = None
        if url:
            link = ExternalLink.objects.filter(url=url).first()
            if link is None:
                link = ExternalLink(
                    url=url,
                    # Shared links outlive one hut's name: a label true for
                    # every place (an empty label would trigger a title
                    # fetch).
                    label="Website",
                    source=self._wodore_organization(),
                )
                link.save(skip_health_check=True)
            GeoPlaceExternalLink.objects.get_or_create(
                geo_place=place, external_link=link
            )

        # Reconcile: drop the website links this import attached for a URL
        # the hut no longer has (other sources' links are not ours).
        stale = GeoPlaceExternalLink.objects.filter(
            geo_place=place,
            external_link__uri_kind__identifier="uri.website",
            external_link__source__slug="wodore",
        )
        if link is not None:
            stale = stale.exclude(external_link=link)
        stale.delete()

    def _mirror_hut_images(self, place: GeoPlace, hut: Hut) -> None:
        """Link the hut's images to the place (the same ``Image`` rows).

        The hut gallery is ``HutImageAssociation``; places have the mirror
        model ``GeoPlaceImageAssociation`` with the same display-score
        bands. Linking the same rows (no file copies) makes the place's
        image endpoint serve the hut's photos — its pins fast path serves
        linked images only, exactly like the hut endpoint — so the place
        stands on its own once the huts model is retired.

        Idempotent (get_or_create per image) and additive on purpose: an
        image removed from the hut is not unlinked; a changed hut score is
        followed. New rows stamp the place's pin clock (the background
        refresh takes over from there and adds external photos) and drop
        its cached image response.
        """
        created = False
        hut_images = HutImageAssociation.objects.filter(hut=hut).select_related("image")
        for association in hut_images:
            row, was_created = GeoPlaceImageAssociation.objects.get_or_create(
                geo_place=place,
                image=association.image,
                defaults={"score": association.score},
            )
            created = created or was_created
            if not was_created and row.score != association.score:
                row.score = association.score
                row.save(update_fields=["score"])
        if created:
            place.images_pinned_at = timezone.now()
            place.save(update_fields=["images_pinned_at"])
            invalidate_for_place(place.slug)  # type: ignore  # slug: str | None (migration-nullable)
