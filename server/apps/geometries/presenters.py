"""Shared GeoPlace presenters: query filters, annotations, result building.

Extracted from ``api.py`` so the search/nearby/amenity controllers share
one implementation of type filtering, source annotation and the
place-dict projection.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from django.db.models import QuerySet

if TYPE_CHECKING:
    from django.http import HttpRequest

    from .models import GeoPlace


def apply_type_filters(
    queryset: QuerySet[GeoPlace],
    types: list[str] | None,
    categories: list[str] | None,
) -> QuerySet[GeoPlace]:
    if categories:
        queryset = queryset.filter(categories__parent__slug__in=categories)
    if types:
        from django.db.models import Q

        type_conditions = Q()
        for type_slug in types:
            if "." in type_slug:
                parent_slug, child_slug = type_slug.split(".", 1)
                type_conditions |= Q(
                    categories__parent__slug=parent_slug, categories__slug=child_slug
                )
            else:
                # Could be either parent or child category
                type_conditions |= Q(categories__slug=type_slug) | Q(
                    categories__parent__slug=type_slug
                )
        queryset = queryset.filter(type_conditions)
    if categories or types:
        queryset = queryset.distinct()
    return queryset


def prefer_classified(current: Any, candidate: Any) -> bool:
    """Whether ``candidate`` replaces ``current`` as a category's row.

    A legacy mode-less row of a category may sit next to its classified one
    (the kind-fk anchor predates mode classifiers): the classified row
    carries the entry's classifier and capacity. Otherwise the first row
    wins.
    """
    return current is None or (
        current.classifier_id is None and candidate.classifier_id is not None
    )


def prefetch_categories(queryset: QuerySet[GeoPlace]) -> QuerySet[GeoPlace]:
    return queryset.prefetch_related(
        "categories",
        "categories__parent",
        "categories__symbol_color",
        "categories__symbol_primitive",
        "categories__symbol_mono",
        # Association rows carry the classifier/extra attributes
        # (geoplace-capacity-and-types-via-categories) — build_categories_data
        # maps them onto the category entries.
        "category_associations__classifier",
        # Per-mode capacities ride their own rows; the presenters project
        # them into the category entries' ``extra.capacity``.
        "operations",
    )


def prefetch_operations(queryset: QuerySet[GeoPlace]) -> QuerySet[GeoPlace]:
    """Prefetch the per-mode operation rows (kind-only projections)."""
    return queryset.prefetch_related("operations")


def capacity_by_mode(place: GeoPlace) -> dict[int, int | None]:
    """``mode`` category id → the capacity stored for the place.

    Capacities live on ``GeoPlaceOperation`` rows, one per mode
    (geoplace-kinds-operations-graph). The API projects each onto the
    type association that carries the same mode classifier, so a client
    reads type and bed count from one entry.
    """
    return {
        operation.mode_id: operation.capacity
        for operation in place.operations.all()  # type: ignore  # reverse FK: plugin-less inference gap
    }


def extra_with_capacity(
    extra: Mapping[str, Any],
    classifier_id: int | None,
    capacities: Mapping[int, int | None],
) -> dict[str, Any]:
    """An association's ``extra`` plus its mode's capacity.

    ``extra.capacity`` is the wire shape clients read (hut parity); a
    capacity already stored in ``extra`` is left untouched.
    """
    merged = dict(extra)
    capacity = capacities.get(classifier_id) if classifier_id is not None else None
    if capacity is not None:
        merged.setdefault("capacity", capacity)
    return merged


def annotate_sources(queryset: QuerySet[GeoPlace]) -> QuerySet[GeoPlace]:
    from django.contrib.postgres.aggregates import JSONBAgg
    from django.db.models.functions import JSONObject

    # Always produce the full shape — narrowing is projection\'s job
    return queryset.annotate(
        sources_data=JSONBAgg(
            JSONObject(
                slug="source_set__slug",
                name="source_set__name_i18n",
                order="source_set__order",
                fullname="source_set__fullname_i18n",
                logo="source_set__logo",
                public="source_set__is_public",
                # the organization's link template + what it is rendered with
                pattern="source_set__link_hut_pattern",
                config="source_set__config",
                source_id="source_associations__source_id",
                props="source_associations__source_props",
            ),
            distinct=True,
        )
    )
    return queryset


def build_categories_data(
    place: GeoPlace, request: HttpRequest
) -> list[dict[str, Any]]:
    from server.apps.symbols.utils import resolve_symbol_urls

    # Association-level attributes (classifier/extra) keyed by category
    # id — prefetched by prefetch_categories (reverse through-model
    # accessor: plugin-less inference gap).
    associations: dict[int, Any] = {}
    for association in place.category_associations.all():  # type: ignore  # reverse through-model accessor
        if prefer_classified(associations.get(association.category_id), association):
            associations[association.category_id] = association

    capacities = capacity_by_mode(place)

    categories_data = []
    for category in place.categories.all():
        # Sub-categories only (geoplace-kind-fk): the anchor kind row
        # moved to the `kind` member — no duplication in both members.
        if place.kind_id is not None and category.pk == place.kind_id:
            continue
        association = associations.get(category.pk)
        category_data: dict[str, Any] = {
            "slug": category.slug,
            "name": category.name_i18n,  # noqa: WPS308  # modeltranslation
            "description": category.description_i18n,  # noqa: WPS308
            # season classification (season.* identifier) and typed
            # per-association attributes, when set
            "classifier": (
                association.classifier.identifier
                if association and association.classifier
                else None
            ),
            "extra": extra_with_capacity(
                (association.extra or {}) if association else {},
                association.classifier_id if association else None,
                capacities,
            ),
        }
        symbol_data = resolve_symbol_urls(category, {"request": request})
        if symbol_data:
            category_data["symbol"] = symbol_data
        categories_data.append(category_data)
    return categories_data


def kind_ref_for(
    category: Any,
    request: Any,
    assoc: Any = None,
    capacities: Mapping[int, int | None] | None = None,
) -> dict[str, Any]:
    """Serialize a kind Category into the preview ref member.

    ``{identifier, slug, color, name, symbol, classifier, extra}`` —
    the localized name, the same symbol URL dict the categories
    member carries, and the anchor association's classifier
    (``mode.*``) + extra (geoplace-kind-fk): a preview that selects
    only ``kind`` needs nothing else.
    """
    from server.apps.symbols.utils import resolve_symbol_urls

    kind_ref: dict[str, Any] = {
        "identifier": category.identifier,
        "slug": category.slug,
        "color": category.color,
        "name": category.name_i18n,  # noqa: WPS308  # modeltranslation
    }
    symbol_data = resolve_symbol_urls(category, {"request": request})
    if symbol_data:
        kind_ref["symbol"] = symbol_data
    if assoc is not None:
        if assoc.classifier is not None:
            kind_ref["classifier"] = assoc.classifier.identifier
        # The anchor kind is the standard-mode type for hut-derived
        # places: its capacity is projected here (never repeated in
        # ``categories``).
        extra = extra_with_capacity(
            assoc.extra or {}, assoc.classifier_id, capacities or {}
        )
        if extra:
            kind_ref["extra"] = extra
    return kind_ref


def build_sources(
    result: dict[str, Any],
    place: GeoPlace,
    media_url: str,
    *,
    lang: str | None = None,
) -> None:
    """Serialize the place's sources ( hut-sheet order: organization ``order``).

    ``lang`` is the requested language — the list endpoints pick names per
    language without switching the active one; the rendered links follow
    the request the same way.
    """
    from django.conf import settings

    from server.apps.organizations.links import object_link
    from server.apps.organizations.schema import (
        OrganizationSourceIdDetailSchema,
    )

    sources = []
    # sources_data is a queryset annotation (annotate_sources), not a
    # model field — django-stubs cannot model .annotate() attributes. The
    # getattr keeps nearby-without-sources working (annotation only applied
    # when the field is selected).
    # ``lang`` reaches the link templates unescaped and the query pattern is
    # not anchored — only a project language code may get through.
    language = lang if lang in settings.LANGUAGE_CODES else settings.LANGUAGE_CODE
    for src in getattr(place, "sources_data", None) or []:
        if src.get("slug") is None:
            continue
        source_id = src.get("source_id")
        link = None
        if source_id and src.get("pattern"):
            # the organization's link to this object, in the request language
            # (None when the pattern is the organization's general page)
            link = object_link(
                src["pattern"],
                slug=src["slug"],
                source_id=source_id,
                props=src.get("props"),
                config=src.get("config"),
                lang=language,
            )
        # New optional members stay absent from the JSON when unset (the
        # pre-existing ``source_id`` keeps its own shape).
        organization: dict[str, Any] = {
            "slug": src["slug"],
            "name": src.get("name"),
            "public": src.get("public"),
        }
        if src.get("fullname"):
            organization["fullname"] = src["fullname"]
        if src.get("logo"):
            organization["logo"] = f"{media_url}{src['logo']}"
        entry: dict[str, Any] = {
            "source": organization,
            "source_id": source_id,
        }
        if link:
            entry["link"] = link
        sources.append(
            OrganizationSourceIdDetailSchema(**entry).model_dump(exclude_unset=True)
        )
    if sources:
        # the hut sheet orders its source buttons by ``Organization.order``
        order = {
            src.get("slug"): (
                src.get("order") if src.get("order") is not None else 2**16
            )
            for src in getattr(place, "sources_data", None) or []
        }
        sources.sort(
            key=lambda item: (
                order.get(item["source"]["slug"], 2**16),
                item["source"]["slug"],
            )
        )
        result["sources"] = sources


def base_result(place: GeoPlace, _media_url: str) -> dict[str, Any]:
    return {
        "name": place.name_i18n,  # noqa: WPS308  # modeltranslation
        "country_code": str(place.country_code) if place.country_code else None,
        "slug": place.slug,
        "elevation": place.elevation,
        "importance": place.importance,
        # Super-root identifier (map.amenity / map.admin / map.natural /
        # none) — the pin-tier discriminator map previews key on
        # (read-performance follow-up: preview selects exactly this)
        "domain": place.domain,
        "location": {
            "lat": place.location.y if place.location else None,
            "lon": place.location.x if place.location else None,
        },
    }


def build_amenity_detail(place: GeoPlace) -> dict[str, Any] | None:
    """Serialize the place's amenity block into the wire shape.

    Served from the new homes (geoplace-kinds-operations-graph task
    4.1): ``opening_hours`` from the standard-mode ``GeoPlaceOperation``
    row, ``opening_months`` from ``GeoPlaceSeasonality`` (fuzzy →
    share round-trip), ``operating_status`` defaults to ``open``
    (the uniform constant the data carried — wire shape preserved).
    Returns ``None`` when the place has no operation or seasonality
    data (callers seed the member anyway so it stays a valid
    field-selection name).
    """
    from .models import Month

    operation = (
        place.operations.filter(mode__slug="standard")  # type: ignore  # reverse FK: plugin-less inference gap
        .only("opening_hours")
        .first()
    )
    seasonality = getattr(place, "seasonality", None)  # plugin-less inference gap

    if operation is None and seasonality is None:
        return None

    # fuzzy vocabulary round-trip (share → fuzzy labels, wire shape)
    share_to_fuzzy = {100: "yes", 75: "yesish", 50: "maybe", 25: "noish", 0: "no"}
    month_names = [
        "jan",
        "feb",
        "mar",
        "apr",
        "may",
        "jun",
        "jul",
        "aug",
        "sep",
        "oct",
        "nov",
        "dec",
    ]
    opening_months: dict[str, str] = {}
    if seasonality is not None:
        for month in Month:
            share = getattr(seasonality, f"month_{month.value:02d}")
            if share is not None:
                opening_months[month_names[month.value - 1]] = share_to_fuzzy.get(
                    share, "maybe"
                )

    return {
        "operating_status": "open",  # uniform constant, wire shape preserved
        "opening_months": opening_months,
        "opening_hours": (operation.opening_hours if operation else {}) or {},
    }


def prefetch_links(queryset: QuerySet[GeoPlace]) -> QuerySet[GeoPlace]:
    """Prefetch public, review-done external links with kind + symbols."""
    from django.db.models import Prefetch

    from .models import GeoPlaceExternalLink

    return queryset.prefetch_related(
        Prefetch(
            "link_associations",
            queryset=GeoPlaceExternalLink.objects.filter(
                external_link__is_active=True,
                external_link__is_public=True,
                external_link__review_status="done",
            )
            .select_related(
                "external_link__uri_kind",
                "external_link__uri_kind__symbol_color",
                "external_link__uri_kind__symbol_mono",
            )
            .order_by("order"),
        )
    )


def build_links_data(place: GeoPlace, request: HttpRequest) -> list[dict[str, Any]]:
    """Serialize the place's links as ``[{uri, url, label, symbol}]``.

    Mirrors ``build_parties_data``: ``uri`` is the URI-kind identifier
    (e.g. ``uri.phone``), ``symbol`` the kind's resolved color/mono
    URLs (external-link-uris).
    """
    from server.apps.symbols.utils import resolve_symbol_urls

    out: list[dict[str, Any]] = []
    # link_associations is the reverse through-model accessor
    # (GeoPlaceExternalLink.geo_place related_name) — plugin-less
    # inference gap, same class as amenity_detail/party_associations.
    for association in place.link_associations.all():  # type: ignore  # reverse through-model accessor
        link = association.external_link
        kind = link.uri_kind
        if kind is None:
            continue  # not expected after the backfill; defensive
        item: dict[str, Any] = {
            "uri": kind.identifier or "uri.website",
            "url": link.url_i18n,
            "label": link.label_i18n or None,
        }
        symbol = resolve_symbol_urls(kind, {"request": request})
        if symbol:
            item["symbol"] = symbol
        out.append(item)
    return out


def prefetch_parties(queryset: QuerySet[GeoPlace]) -> QuerySet[GeoPlace]:
    """Prefetch role-classified party associations (links + symbols)."""
    return queryset.prefetch_related(
        "party_associations__role",
        "party_associations__party__symbol_color",
        "party_associations__party__symbol_mono",
        "party_associations__party__link_associations__external_link",
    )


def build_parties_data(place: GeoPlace, request: HttpRequest) -> list[dict[str, Any]]:
    """Public party payload per place: ``[{role, slug, name, links, symbol}]``.

    Skips inactive/non-public parties (public API surface). Callers
    prefetch via :func:`prefetch_parties`.
    """
    from server.apps.symbols.utils import resolve_symbol_urls

    parties = []
    for assoc in place.party_associations.all():  # type: ignore  # reverse FK: plugin-less inference gap  # prefetched by caller
        party = assoc.party
        if not (party.is_active and party.is_public):
            continue
        parties.append(
            {
                "role": assoc.role.identifier,
                "slug": party.slug,
                "name": party.name_i18n,  # noqa: WPS308  # modeltranslation
                "links": [
                    {
                        "url": link.external_link.url,
                        "label": link.external_link.label_i18n,  # noqa: WPS308
                    }
                    for link in party.link_associations.all()
                ],
                "symbol": resolve_symbol_urls(party, {"request": request}),
            }
        )
    return parties
