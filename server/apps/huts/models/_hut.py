import datetime
import typing as t
from collections.abc import Collection
from typing import Any, override

from easydict import EasyDict
from hut_services import (
    AnswerEnum,
    BaseService,
    HutSchema,
    PhotosMode,
)
from hut_services.core.guess import guess_slug_name

from django_countries.fields import CountryField
from modeltrans.fields import TranslationField

from django.conf import settings
from django.contrib.gis.db import models
from django.contrib.gis.db.models import Index as GISIndex
from django.contrib.gis.db.models.functions import Distance
from django.contrib.gis.geos import Point as dbPoint
from django.contrib.gis.measure import D
from django.contrib.postgres.indexes import GinIndex
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import transaction
from django.db.models import F, Q, Value
from django.db.models.fetch_modes import FetchMode
from django.db.models.functions import Concat, Lower
from django.utils import timezone
from django.utils.translation import get_language
from django.utils.translation import gettext_lazy as _

from server.apps.contacts.models import Contact, ContactFunction
from server.apps.images.models import Image
from server.apps.organizations.links import render_link_pattern
from server.apps.organizations.models import Organization
from server.apps.owners.models import Owner
from server.apps.translations.detect import detect_main_language
from server.core import UpdateCreateStatus
from server.core.models import TimeStampedModel

from ..managers import HutManager
from ..schemas_booking import HutBookingsSchema
from ._associations import (
    HutContactAssociation,
    HutImageAssociation,
    HutOrganizationAssociation,
)
from ._hut_source import HutSource

if t.TYPE_CHECKING:
    # stub-only type (django-stubs): reverse-relation manager annotation below
    from django.db.models.fields.related_descriptors import RelatedManager
from server.apps.categories.models import Category

from ._hut_type import HutTypeHelper

SERVICES: dict[str, BaseService[Any]] = settings.SERVICES


def primary_name(i18n_fields: dict[str, Any]) -> str | None:
    """Primary (base language) name from the translated name fields."""
    for code in ("de", "en", "fr", "it"):
        if i18n_fields.get(f"name_{code}"):
            return i18n_fields[f"name_{code}"]
    return None


class _ReviewStatusChoices(models.TextChoices):
    new = "new", _("new")
    review = "review", _("review")
    done = "done", _("done")
    rework = "rework", _("needs rework")
    reject = "reject", _("reject")


def _monthly_open_default_value() -> dict[str, AnswerEnum]:
    return {f"month_{m:02}": AnswerEnum["unknown"] for m in range(1, 13)}


class Hut(TimeStampedModel):
    # Reverse relation to `HutSource` (explicit for type checkers without the
    # django-stubs mypy plugin, which cannot infer `related_name` managers).
    hut_sources: "RelatedManager[HutSource]"
    # Original values tracked in `from_db()` to detect changes in `save()`.
    _orig_slug: str | None
    _orig_review_status: str | None

    # Custom manager; see `HutManager`. The ignore is required for
    # plugin-less Pyright, which flags custom-manager overrides on every
    # Django model (mutable manager invariance — django-stubs relies on its
    # mypy plugin for this, see https://github.com/typeddjango/django-stubs).
    objects: HutManager = HutManager()

    UPDATE_SCHEMA_FIELDS = (
        "slug",
        "name",
        "note",
        "description",
        # "description_attribution",
        "location",
        "url",
        "country_code",
        "capacity",
        "type",
        "photos",
        "photos_attribution",
        "images",
        "hut_type",
        "is_public",
        "is_active",
        "is_modified",
        "open_monthly",
    )
    ReviewStatusChoices = _ReviewStatusChoices
    # translations
    i18n = TranslationField(
        fields=("name", "description", "note"),
        fallback_language_field="main_language",
    )
    # Source language of this hut's texts; all other languages are
    # translated from it (see `app update_translations`).
    main_language = models.CharField(
        max_length=10,
        choices=settings.LANGUAGES,
        default=settings.LANGUAGE_CODE,
        verbose_name=_("Main language"),
        help_text=_(
            "Language of the original texts; other languages are translated from it."
        ),
    )
    # LLM quality score (1-10) of the main-language description;
    # NULL = never assessed (see `app assess_descriptions`).
    description_quality = models.PositiveSmallIntegerField(
        null=True,
        blank=True,
        validators=[MinValueValidator(1), MaxValueValidator(10)],
        verbose_name=_("Description quality"),
        help_text=_(
            "LLM quality score of the description: 1 = low (thin/marketing "
            "text), 10 = excellent. Empty means not assessed yet."
        ),
    )
    description_quality_at = models.DateTimeField(
        null=True,
        blank=True,
        verbose_name=_("Description quality assessed at"),
    )

    slug = models.SlugField(unique=True, verbose_name=_("Slug"), db_index=True)
    review_status = models.CharField(
        max_length=12,
        choices=ReviewStatusChoices.choices,
        default=ReviewStatusChoices.review,
        verbose_name=_("Review status"),
    )
    review_comment = models.TextField(
        blank=True, default="", max_length=10000, verbose_name=_("Review comment")
    )
    is_active = models.BooleanField(
        default=True,
        db_index=True,
        verbose_name=_("Active"),
        help_text=_("Only shown to admin if not active"),
    )
    is_public = models.BooleanField(
        default=False,
        db_index=True,
        verbose_name=_("Public"),
        help_text=_("Only shown to editors if not public"),
    )
    is_modified = models.BooleanField(
        default=False,
        db_index=True,
        verbose_name=_("Modifed"),
        help_text=_("Any modification compared to the original source were done"),
    )
    name = models.CharField(max_length=100, verbose_name=_("Name"))
    name_i18n: str  # for typing
    description = models.TextField(max_length=10000, verbose_name="Description")
    description_i18n: str  # for typing
    description_attribution = models.CharField(
        blank=True,
        default="",
        max_length=1000,
        verbose_name=_("Descripion attribution"),
    )

    hut_owner = models.ForeignKey(
        "owners.Owner",
        null=True,
        blank=True,
        on_delete=models.RESTRICT,
        related_name="huts",
        verbose_name=_("Hut owner."),
        help_text=_("For example 'SAC Bern' ..."),
    )
    contact_set = models.ManyToManyField(
        Contact,
        through=HutContactAssociation,
        related_name="huts",
        verbose_name=_("Contacts"),
    )
    url = models.URLField(blank=True, default="", max_length=200, verbose_name=_("URL"))
    note = models.TextField(
        blank=True,
        default="",
        max_length=2000,
        verbose_name=_("Note"),
        help_text=_("Public note, might be some important information"),
    )  # TODO: maybe notes with mutlipe notes and category
    note_i18n: str  # for typing

    photos = models.CharField(
        blank=True, default="", max_length=1000, verbose_name=_("Hut photo")
    )
    photos_attribution = models.CharField(
        blank=True, default="", max_length=1000, verbose_name=_("Hut photo attribution")
    )
    images_pinned_at = models.DateTimeField(
        blank=True,
        null=True,
        verbose_name=_("Images pinned at"),
        help_text=_("Last pin sync from providers."),
    )
    image_set = models.ManyToManyField(
        Image,
        through=HutImageAssociation,
        related_name="huts",
        verbose_name=_("Images"),
    )
    country_field = CountryField()
    location = models.PointField(blank=False, verbose_name=_("Location"))
    elevation = models.DecimalField(
        null=True,
        blank=True,
        max_digits=5,
        decimal_places=1,
        verbose_name=_("Elevation"),
    )
    capacity_open = models.PositiveSmallIntegerField(
        blank=True, null=True, verbose_name=_("Capacity if open")
    )
    capacity_closed = models.PositiveSmallIntegerField(
        blank=True,
        null=True,
        verbose_name=_("Capacity if closed"),
        help_text=_("Only if an additional shelter is available, e.g. during winter."),
    )
    open_monthly = models.JSONField(
        default=_monthly_open_default_value,
        verbose_name=_("Hut Open"),
        # help_text=_(
        #    'Possible values: "yes", "yesish", "maybe", "no", "noish" or "unknown". "url" is a link to information when it is open or closed.'
        # ),
    )

    hut_type_open = models.ForeignKey(
        Category,
        related_name="huts_open",
        on_delete=models.RESTRICT,
        verbose_name=_("Hut type if open"),
        db_index=True,
        limit_choices_to=Q(parent__slug=settings.HUTS_CATEGORY_PARENT),
    )
    hut_type_closed = models.ForeignKey(
        Category,
        null=True,
        blank=True,
        related_name="huts_closed",
        on_delete=models.RESTRICT,
        verbose_name=_("Hut type if closed"),
        db_index=True,
        limit_choices_to=Q(parent__slug=settings.HUTS_CATEGORY_PARENT),
    )
    availability_source_ref = models.ForeignKey(
        Organization,
        null=True,
        blank=True,
        related_name="hut_availability_source_set",
        on_delete=models.SET_NULL,
        verbose_name=_("Availability Source Reference"),
        help_text=_(
            "Organization providing online booking/availability data for this hut"
        ),
        db_index=True,
    )
    # organizations = models.ManyToManyField(Organization, related_name="huts", db_table="hut_organization_association")
    org_set = models.ManyToManyField(
        Organization,
        through=HutOrganizationAssociation,
        verbose_name=_("Sources"),
        help_text=_(
            "This is used to link a hut to different organizations/portals, for example 'SAC', 'Open Stree Map', 'Gipfelbuch', ..."
        ),
    )  # , related_name="huts")
    # photos: List[Photo] = Field(default_factory=list, sa_column=Column(PydanticType(List[Photo])))

    # infrastructure: dict = Field(
    #     default_factory=dict, sa_column=Column(JSON)
    # )  # TODO, better name. Maybe use infra and service separated, external table
    # access: Access = Field(default_factory=Access, sa_column=Access.get_sa_column())
    # monthly: Monthly = Field(default_factory=Monthly, sa_column=Monthly.get_sa_column())

    # type: ignore[assignment] below: Expressions in `ordering` (Lower) make the
    # Meta type structurally incompatible with the abstract base Meta — a known
    # django-stubs/Pyright limitation, harmless at runtime.
    class Meta:
        verbose_name = _("Hut")
        ordering = (Lower("name_i18n"),)
        indexes = (
            GinIndex(fields=["i18n"]),
            GinIndex(
                fields=["name"], name="hut_name_gin_idx", opclasses=["gin_trgm_ops"]
            ),
            # Composite index for most common query pattern in API endpoints
            models.Index(
                fields=["is_active", "is_public"], name="hut_active_public_idx"
            ),
            # Spatial index for location-based queries (GIST index)
            GISIndex(fields=["location"], name="hut_location_gist_idx"),
        )
        constraints = (
            models.CheckConstraint(
                name="%(app_label)s_%(class)s_country_valid",
                condition=models.Q(country_field__in=settings.COUNTRIES_ONLY),
            ),
            models.CheckConstraint(
                name="%(app_label)s_%(class)s_review_status_valid",
                condition=models.Q(review_status__in=_ReviewStatusChoices.values),
            ),
            models.CheckConstraint(
                name="%(app_label)s_%(class)s_main_language_valid",
                condition=models.Q(main_language__in=settings.LANGUAGE_CODES),
            ),
            models.CheckConstraint(
                name="%(app_label)s_%(class)s_description_quality_valid",
                condition=models.Q(description_quality__isnull=True)
                | (
                    models.Q(description_quality__gte=1)
                    & models.Q(description_quality__lte=10)
                ),
            ),
        )

    def __str__(self) -> str:
        return self.name_i18n

    @classmethod
    @override
    def from_db(
        cls,
        db: str | None,
        field_names: Collection[str],
        values: Collection[Any],
        *,
        fetch_mode: FetchMode | None = None,
    ) -> "Hut":
        instance = super().from_db(db, field_names, values, fetch_mode=fetch_mode)

        # save original values, when model is loaded from database,
        # in a separate attribute on the model
        values = dict(zip(field_names, values))
        instance._orig_slug = values.get("slug")  # type: ignore
        instance._orig_review_status = values.get("review_status")  # type: ignore
        return instance

    @override
    def save(self, *args: Any, **kwargs: Any) -> None:
        if not self.slug:
            self.slug = self.create_unique_slug_name(self.name_i18n)
        # if updated
        if not self._state.adding and self.slug != self._orig_slug:  # updates # type: ignore
            self.slug = self.create_unique_slug_name(self.slug)
        to_save = []
        if (
            not self._state.adding
            and self.review_status != self._orig_review_status
            and self._orig_review_status != self.ReviewStatusChoices.reject.value
            and self.review_status == self.ReviewStatusChoices.done.value
        ):
            for hs in self.hut_sources.all():
                if hs.review_status not in [
                    hs.ReviewStatusChoices.failed,
                    hs.ReviewStatusChoices.reject,
                    hs.ReviewStatusChoices.old,
                ]:
                    hs.review_status = hs.ReviewStatusChoices.done
                    to_save.append(hs)

        with transaction.atomic():
            for s in to_save:
                # TODO: save does not work!!
                s.save()
            super().save(*args, **kwargs)

    def next(self) -> int | None:
        """Returns next hut"""
        order_by = Lower("name")
        first_hut = Hut.objects.all().order_by(order_by).first()
        first_id = first_hut.id if first_hut else None
        next_id_dict = (
            Hut.objects.annotate(lowername=order_by)
            .filter(lowername__gt=self.name.lower())
            .order_by("lowername")
            .values("id")
            .first()
        )
        return next_id_dict.get("id") if next_id_dict else first_id

    def prev(self) -> int | None:
        order_by = Lower("name")
        last_hut = Hut.objects.all().order_by(order_by).last()
        last_id = last_hut.id if last_hut else None
        prev_id_dict = (
            Hut.objects.annotate(lowername=order_by)
            .filter(lowername__lt=self.name.lower())
            .order_by("lowername")
            .values("id")
            .last()
        )
        return prev_id_dict.get("id") if prev_id_dict else last_id

    @classmethod
    def _convert_source(
        cls, hut_source: HutSource, include_photos: PhotosMode = PhotosMode.EMBEDDED
    ) -> HutSchema:
        """Convert a stored source via its organization's service.

        Args:
            hut_source: The stored `HutSource` row.
            include_photos: [`PhotosMode`][hut_services.PhotosMode] - `EMBEDDED`
                (default) only converts photos already part of the stored source
                data and never makes extra provider requests; `ALL` fetches
                everything; `NONE` skips photos entirely.
        """
        org = hut_source.organization.slug
        service: BaseService[Any] | None = SERVICES.get(org)
        if service is None:
            err_msg = f"No service for organization '{org}' found."
            raise NotImplementedError(err_msg)
        return service.convert(hut_source, include_photos=include_photos)

    def add_organization(
        self, hut_source: HutSource, add_to_source: bool = True
    ) -> None:
        new_org = HutOrganizationAssociation(
            hut=self,
            organization=hut_source.organization,
            props=hut_source.source_properties,
            source_id=hut_source.source_id,
        )
        new_org.save()
        if add_to_source:
            hut_source.hut = self
            hut_source.save()

    @classmethod
    def create_from_source(
        cls,
        hut_source: HutSource,
        review: bool = True,
        include_photos: PhotosMode = PhotosMode.EMBEDDED,
        _review_status: "Hut.ReviewStatusChoices | None" = None,
    ) -> "Hut":
        hut = cls._convert_source(hut_source, include_photos=include_photos)
        return cls.create_from_schema(
            hut_schema=hut,
            review=review,
            _hut_source=hut_source,
            _review_status=_review_status,
        )

    @classmethod
    def create_from_schema(
        cls,
        hut_schema: HutSchema,
        review: bool = True,
        is_modified: bool = False,
        _hut_source: HutSource | None = None,
        _review_status: "Hut.ReviewStatusChoices | None" = None,
    ) -> "Hut":
        if _review_status is not None:
            review_status = _review_status
        else:
            review_status = (
                Hut.ReviewStatusChoices.new if review else Hut.ReviewStatusChoices.done
            )

        # hut_schema = translate_hut(hut_schema)

        ## Translations -> Better solution?
        i18n_fields = {}
        for field in ["name", "description", "notes"]:
            model = getattr(hut_schema, field)
            if not model:
                continue
            if field == "notes":
                model = model[0]
            for code, value in model.model_dump(by_alias=True).items():
                out_field = "note" if field == "notes" else field
                if value:
                    i18n_fields[f"{out_field}_{code}"] = value
        _name = primary_name(i18n_fields)
        if _name:
            i18n_fields["name"] = _name
            # modeltrans' patched ``Hut(...)`` init rejects passing the base
            # field together with its default-language virtual field
            # ("name" + "name_de"). ``primary_name`` prefers 'de', so when a
            # source provides German names (hhde, gipfelbuch, sac, ...) the
            # pair is identical — drop the virtual field instead of crashing
            # the whole hut import on the first German-only source.
            i18n_fields.pop(f"name_{settings.LANGUAGE_CODE}", None)
        main_language = detect_main_language(
            {code: i18n_fields.get(f"name_{code}") for code in settings.LANGUAGE_CODES}
        )
        type_closed = (
            HutTypeHelper.values[str(hut_schema.hut_type.if_closed.value)]
            if hut_schema.hut_type.if_closed
            else None
        )

        hut_db = Hut(
            # TODO desc lic
            # description_attribution=hut_schema.description_attribution,
            location=dbPoint(hut_schema.location.lon_lat),
            elevation=hut_schema.location.ele,
            capacity_open=hut_schema.capacity.if_open,
            capacity_closed=hut_schema.capacity.if_closed,
            url=hut_schema.url,
            is_active=hut_schema.is_active,
            is_public=hut_schema.is_public,
            country_field=hut_schema.country_code or "CH",
            # photos=hut_schema.photos[0].thumb or hut_schema.photos[0].url if hut_schema.photos else "",
            # photos_attribution=hut_schema.photos[0].attribution if hut_schema.photos else "",
            hut_type_open=HutTypeHelper.values[str(hut_schema.hut_type.if_open.value)],
            hut_type_closed=type_closed,
            review_status=review_status,
            main_language=main_language or settings.LANGUAGE_CODE,
            is_modified=is_modified or hut_schema.extras.get("is_modified", False),
            open_monthly=hut_schema.open_monthly.model_dump(),
            **i18n_fields,
        )
        if hut_db.hut_type_open.slug == "hut" and hut_db.capacity_closed:
            if (hut_db.elevation or 0) < 3000:
                hut_db.hut_type_closed = HutTypeHelper.values["selfhut"]
            else:
                hut_db.hut_type_closed = HutTypeHelper.values["bivouac"]
        ## Owner stuff -> add to Owner
        src_hut_owner = hut_schema.owner
        owner = None
        if src_hut_owner:
            # try:
            i18n_fields = {}
            defaults = src_hut_owner.model_dump(by_alias=True)
            for field in ["note"]:
                model = getattr(src_hut_owner, field)
                if not model:
                    continue
                for code, value in model.model_dump(by_alias=True).items():
                    i18n_fields[f"{field}_{code}"] = value
                if field in defaults:
                    del defaults["note"]
            if "contacts" in defaults:
                del defaults["contacts"]
            if "slug" in defaults:
                del defaults["slug"]
            defaults.update(i18n_fields)
            owner, _created = Owner.objects.get_or_create(
                slug=src_hut_owner.slug, defaults=defaults
            )
            hut_db.hut_owner = owner

        # Contact Stuff
        # TODO check if numbers or email already exist -> update
        src_hut_contacts = hut_schema.contacts
        contacts: list[Contact] = []
        for c in src_hut_contacts:
            name = (
                c.function.replace("_", " ").replace("-", " ") if c.function else None
            )
            priority = 100 if c.function == "private_contact" else 10
            function = (
                ContactFunction.objects.get_or_create(
                    defaults={"name": name, "priority": priority}, slug=c.function
                )[0]
                if c.function
                else None
            )
            contact = Contact(
                name=c.name,
                email=c.email,
                phone=c.phone,
                mobile=c.mobile,
                function=function,
                url=c.url,
                address=c.address,
                is_active=c.is_active,
                is_public=c.is_public,
            )
            contacts.append(contact)
            # Contact is saved later in a atomic transaction

        # Photos

        # write to DB as one transaction
        with transaction.atomic():
            if _hut_source is not None and hut_schema.is_bookable:
                hut_db.availability_source_ref = _hut_source.organization
            hut_db.save()
            hut_db.refresh_from_db()
            if _hut_source is not None:
                hut_db.add_organization(_hut_source)
            # TODO: order if contacts were already added
            if contacts:
                for i, c in enumerate(contacts):
                    c.save()
                    c.refresh_from_db()
                    a = HutContactAssociation(contact=c, hut=hut_db, order=i)
                    a.save()
            # PHOTOS
            src_hut_photos = hut_schema.photos
            last_img = (
                HutImageAssociation.objects.filter(hut=hut_db)
                .order_by("-score")
                .first()
            )
            # Imports stack upward from UPLOAD_DEFAULT_SCORE (newest import
            # first) and stop at SCORE_MAX — the API contract caps scores at
            # 100, so the per-photo increments must not run past it.
            photo_score = HutImageAssociation.import_score(
                last_img.score if last_img else None
            )
            for photo in src_hut_photos:
                img = Image.create_image_from_schema(
                    photo,
                    path=f"huts/{hut_db.slug}",
                    default_caption=hut_db.name,
                    tags=["hut"],
                )
                if img:
                    img.save()
                    img.refresh_from_db()
                    pa = HutImageAssociation(image=img, hut=hut_db, score=photo_score)
                    photo_score = HutImageAssociation.import_score(photo_score)
                    pa.save()
                    # hut_db.image_set.add(img)
        return hut_db

    @classmethod
    def update_from_source(
        cls,
        hut_db: "Hut",
        hut_source: HutSource,
        review: bool = True,
        include_photos: PhotosMode = PhotosMode.EMBEDDED,
        force_overwrite: bool = False,  # overwrite exisitng entries
        force_overwrite_include: t.Sequence[
            str
        ] = [],  # set a list which field which should be overwritten
        force_overwrite_exclude: t.Sequence[str] = [],  # ... exclude when overwritten
        force_none: bool = False,  # force t oset value to none (overwrite is needed)
        _review_status: "Hut.ReviewStatusChoices | None" = None,
    ) -> tuple["Hut", UpdateCreateStatus]:
        hut_schema = cls._convert_source(hut_source, include_photos=include_photos)
        # hut_schema = translate_hut(hut_schema)
        return cls.update_from_schema(
            hut_db=hut_db,
            hut_schema=hut_schema,
            review=review,
            force_overwrite=force_overwrite,
            force_overwrite_include=force_overwrite_include,
            force_overwrite_exclude=force_overwrite_exclude,
            force_none=force_none,
            _hut_source=hut_source,
            _review_status=_review_status,
        )

    @classmethod
    def update_from_schema(
        cls,
        hut_db: "Hut",
        hut_schema: HutSchema,
        review: bool = True,
        force_overwrite: bool = False,  # overwrite exisitng entries
        force_overwrite_include: t.Sequence[
            str
        ] = [],  # set a list which field which should be overwritten
        force_overwrite_exclude: t.Sequence[str] = [],  # ... exclude when overwritten
        force_none: bool = False,  # force t oset value to none (overwrite is needed)
        set_modified: bool = False,
        _hut_source: HutSource | None = None,
        _review_status: "Hut.ReviewStatusChoices | None" = None,
    ) -> tuple["Hut", UpdateCreateStatus]:
        if _review_status is not None:
            review_status = _review_status
        else:
            review_status = Hut.ReviewStatusChoices.review if review else None
        updates = hut_schema.model_dump(
            by_alias=False,
            # exclude_unset=True,
            # exclude_none=True,
            include=set(cls.UPDATE_SCHEMA_FIELDS),
        )
        ### Translations -> Better solution?
        i18n_fields = {}
        # if "description" in updates:
        #    updates["description_attribution"] = hut_schema.description_attribution
        for field in ["name", "description", "notes"]:
            model = updates.get(field)
            if not model:
                continue
            del updates[field]
            if field == "notes":
                model = model[0]
            for code, value in model.items():
                out_field = "note" if field == "notes" else field
                i18n_fields[f"{out_field}_{code}"] = value
        updates.update(i18n_fields)
        _name = primary_name(updates)
        if _name:
            updates["name"] = _name
        _main_language = detect_main_language(
            {code: updates.get(f"name_{code}") for code in settings.LANGUAGE_CODES}
        )
        if _main_language:
            updates["main_language"] = _main_language
        if "location" in updates and hut_schema.location.ele is not None:
            updates["elevation"] = hut_schema.location.ele
        if "location" in updates:
            updates["location"] = dbPoint(hut_schema.location.lon_lat)
        # if "capacity_open" in updates and hut_schema.capacity.if_open is None:
        #    del updates["capacity_open"]
        # if "capacity_closed" in updates and hut_schema.capacity.if_closed is None:
        #    del updates["capacity_closed"]
        if "country_code" in updates:
            updates["country_field"] = updates["country_code"] or "CH"
            del updates["country_code"]
        if "capacity" in updates:
            del updates["capacity"]
            updates["capacity_open"] = hut_schema.capacity.if_open
            updates["capacity_closed"] = hut_schema.capacity.if_closed
        # if "photos" in updates:
        #    updates["photos"] = hut_schema.photos[0].thumb or hut_schema.photos[0].url if hut_schema.photos else ""
        #    updates["photos_attribution"] = hut_schema.photos[0].attribution if hut_schema.photos else ""
        if "photos" in updates:
            del updates["photos"]
            updates["images"] = list[t.Any]()  # type: ignore  # heterogenous update payload accumulator
            for p in hut_schema.photos:
                img = Image.create_image_from_schema(
                    p,
                    path=f"huts/{hut_db.slug}",
                    default_caption=hut_db.name,
                    tags=["hut"],
                )
                if img:
                    updates["images"].append(img)
            # updates["photos"] = hut_schema.photos[0].thumb or hut_schema.photos[0].url if hut_schema.photos else ""
            # updates["photos_attribution"] = hut_schema.photos[0].attribution if hut_schema.photos else ""
        if "hut_type" in updates:
            del updates["hut_type"]
            updates["hut_type_open"] = HutTypeHelper.values[
                str(hut_schema.hut_type.if_open.value)
            ]
            updates["hut_type_closed"] = (
                HutTypeHelper.values[str(hut_schema.hut_type.if_closed.value)]
                if hut_schema.hut_type.if_closed
                else None
            )
        if _hut_source is not None and hut_schema.is_bookable:
            updates["availability_source_ref"] = _hut_source.organization
        if set_modified or hut_schema.extras.get("is_modified", False):
            updates["is_modified"] = True
        updated = UpdateCreateStatus.no_change

        changes = ""
        with transaction.atomic():
            for f, v in updates.items():
                # image create/update
                if f == "images":  # type: ignore[attr-defined]
                    last_img = (
                        HutImageAssociation.objects.filter(hut=hut_db)
                        .order_by("-score")
                        .first()
                    )
                    # Imports stack upward from UPLOAD_DEFAULT_SCORE (newest
                    # import first) and stop at SCORE_MAX — the API contract
                    # caps scores at 100, so the per-photo increments must
                    # not run past it.
                    photo_score = HutImageAssociation.import_score(
                        last_img.score if last_img else None
                    )
                    for img in v:
                        img.save()
                        img.refresh_from_db()
                        _assoc, created = HutImageAssociation.objects.update_or_create(
                            image=img, hut=hut_db, defaults={"score": photo_score}
                        )
                        # pa.save()
                        photo_score = HutImageAssociation.import_score(photo_score)
                        # hut_db.image_set.add(i)
                        if created:
                            updated = UpdateCreateStatus.updated
                            changes += f"* Added '{img}\n"
                    continue
                # 1. Only update if no entry or forced
                # 2. Force to set None as well
                if (
                    (
                        getattr(hut_db, f) in ["", None]  # Value is still empty
                        or (  # -> check for overwrite force ...
                            # only overwrite without any fields specified -> overwrite all
                            (
                                force_overwrite
                                and not force_overwrite_exclude
                                and not force_overwrite_include
                            )
                            or (  # some fields (include or exclude) is defined (exclusive or)
                                (
                                    force_overwrite
                                    and f in force_overwrite_include
                                    and not force_overwrite_exclude
                                )
                                or (
                                    force_overwrite
                                    and f not in force_overwrite_exclude
                                    and not force_overwrite_include
                                )
                            )
                        )
                    )
                    and (
                        v not in ["", None] or force_none
                    )  # only write 'None' if foced to
                    and getattr(hut_db, f) != v  # only update if value is not the same
                ):
                    old_value = getattr(hut_db, f)
                    # special comparision for dbPoint -> valus are always different because it is a class
                    if isinstance(v, dbPoint) and v.tuple == old_value.tuple:  # type: ignore[attr-defined]
                        continue
                    setattr(hut_db, f, v)
                    sp = (
                        "'"
                        if len(str(old_value)) < 100 and len(str(v)) < 100
                        else "\n---\n"
                    )
                    changes += (
                        f"* Changed '{f}' from {sp}{old_value}{sp} to {sp}{v}{sp}\n"
                    )
                    updated = UpdateCreateStatus.updated
            # Update review field
            if updated == UpdateCreateStatus.updated and hut_db.review_status not in [
                Hut.ReviewStatusChoices.reject,
                Hut.ReviewStatusChoices.new,
            ]:
                status = (
                    review_status
                    if review_status != Hut.ReviewStatusChoices.rework
                    else None
                )
                hut_db.add_review_comment(
                    title="Field changes", text=changes, status=status
                )
            hut_db.save()
            # check for new organization
            if (
                _hut_source is not None
                and _hut_source.organization not in hut_db.org_set.all()
            ):
                hut_db.add_organization(_hut_source)
        hut_db.refresh_from_db()
        return hut_db, updated

    @classmethod
    def update_or_create(
        cls,
        hut_schema: HutSchema | None = None,
        hut_source: HutSource | None = None,
        review: bool | None = None,
        include_photos: PhotosMode = PhotosMode.EMBEDDED,
        force_overwrite: bool = False,  # overwrite exisitng entries
        force_overwrite_include: t.Sequence[
            str
        ] = [],  # set a list which field which should be overwritten
        force_overwrite_exclude: t.Sequence[str] = [],  # ... exclude when overwritten
        force_none: bool = False,  # force t oset value to none (overwrite is needed)
        _review_status_update: "Hut.ReviewStatusChoices | None" = None,
        _review_status_create: "Hut.ReviewStatusChoices | None" = None,
    ) -> tuple["Hut", UpdateCreateStatus]:
        """Create or update either from a `HutSchema` or `HutSource` model.

        Args:
            hut_schema: Hut schema object, can be used together with `hut_source`.
            hut_source: Hut source model (from db), either `hut_source` or `hut_schema` is required.
            review: Set status to `review`. Per default it is set to `True` if an object is created and `review` is either `True` or `None`.
                    If object is updated the status is not changed if set to `False` or `None`.
            _review_status_update: Force `review` status to this value if updated, `review` is ignored.
            _review_status_create: Force `review` status to this value if created, `review` is ignored.

        Returns:
            Created or updated `Hut` model and a bool if it was created or only updated (`created`)."""

        # Check if it already exist
        location: dbPoint | None = None
        if hut_schema is not None and hut_schema.location:
            location = dbPoint(hut_schema.location.lon_lat)
        elif hut_source is not None and hut_source.location:
            location = (
                hut_source.location
            )  # (hut_source.location.x, hut_source.location.y)
        hut_db = None
        if location is not None:
            hut_db = (
                cls.objects.filter(location__distance_lt=(location, D(m=30)))
                .annotate(distance=Distance("location", location))
                .order_by("distance")
                .first()
            )
        if hut_db is not None:
            # do update
            if hut_schema is None and hut_source is not None:
                return cls.update_from_source(
                    hut_db=hut_db,
                    hut_source=hut_source,
                    review=bool(review),
                    include_photos=include_photos,
                    force_overwrite=force_overwrite,
                    force_overwrite_include=force_overwrite_include,
                    force_overwrite_exclude=force_overwrite_exclude,
                    force_none=force_none,
                    _review_status=_review_status_update,
                )
            if hut_schema is not None:
                return cls.update_from_schema(
                    hut_db=hut_db,
                    hut_schema=hut_schema,
                    _hut_source=hut_source,
                    force_overwrite=force_overwrite,
                    force_overwrite_include=force_overwrite_include,
                    force_overwrite_exclude=force_overwrite_exclude,
                    force_none=force_none,
                    review=bool(review),
                    _review_status=_review_status_update,
                )

        if hut_schema is None and hut_source is not None:
            return (
                cls.create_from_source(
                    hut_source=hut_source,
                    review=bool(review),
                    include_photos=include_photos,
                    _review_status=_review_status_create,
                ),
                UpdateCreateStatus.created,
            )
        if hut_schema is not None:
            return (
                cls.create_from_schema(
                    hut_schema=hut_schema,
                    _hut_source=hut_source,
                    review=bool(review),
                    _review_status=_review_status_create,
                ),
                UpdateCreateStatus.created,
            )
        err_msg = "Either 'hut_schema' or 'hut_source' is required."
        raise UserWarning(err_msg)

    def add_review_comment(
        self,
        title: str | None = None,
        text: str = "",
        status: ReviewStatusChoices | None = None,
        append: bool = True,
    ) -> str:
        """Adds a review comment, if title included a date is added automatically."""
        title_date = (
            f"\n\n~~~ {timezone.localtime().strftime('%Y-%m-%d %H:%M')}\n{title}\n\n"
            if title is not None
            else ""
        )
        comment = self.review_comment
        if append:
            comment += f"{title_date}{text}"
        else:
            comment = f"{title_date}{text}\n\n{comment}"
        self.review_comment = comment.strip()
        if status is not None:
            self.review_status = status
        return comment

    # def bookings(
    #    self,
    #    date: datetime.datetime | datetime.date | t.Literal["now"] | None = None,
    #    days: int | None = None,
    # ) -> "HutBookingsSchema | None":
    #    source_id = self.orgs_source.source_id
    #    source = self.org_set.get(source_id=source_id).slug
    #    b = self.get_bookings(date=date, days=days, source_ids=[source_id], source=source)
    #    return b[0] if b else None

    @classmethod
    def get_bookings(
        cls,
        date: datetime.datetime | datetime.date | str | None = None,
        days: int | None = None,
        source_ids: list[int] | None = None,
        source: str | None = None,
        hut_ids: list[int] | None = None,
        hut_slugs: list[str] | None = None,
        lang: str = "de",
        request_interval: float | None = None,
    ) -> list["HutBookingsSchema"]:
        """
        Fetch availability data from the database.

        Args:
            date: Start date for bookings. Can be datetime, date, string date,
                  or special values "now"/"weekend". Supports formats:
                  dd.mm.yyyy, dd.mm.yy, yyyy-mm-dd, yy-mm-dd, yyyy/mm/dd, yy/mm/dd
            days: Number of days to fetch
            source_ids: Filter by source IDs
            source: Filter by source organization slug
            hut_ids: Filter by hut IDs
            hut_slugs: Filter by hut slugs
            lang: Language code (kept for API compatibility)
            request_interval: Kept for API compatibility (not used for DB queries)

        Returns:
            List of HutBookingsSchema objects with availability data

        Note: The request_interval parameter is kept for API compatibility but is not used
        since we're fetching from the database instead of external services.
        """
        from collections import defaultdict

        from server.apps.availability.models import HutAvailability
        from server.apps.availability.utils import parse_availability_date

        from ..schemas_booking import HutBookingSchema, HutBookingsSchema

        # Parse date parameter using utility function
        start_datetime = parse_availability_date(date)
        start_date = start_datetime.date()

        # Calculate end date
        if days is None:
            days = 1
        end_date = start_date + datetime.timedelta(days=days)

        # Build queryset for HutAvailability
        availability_qs = HutAvailability.objects.filter(
            availability_date__gte=start_date,
            availability_date__lt=end_date,
        ).select_related(
            "hut",
            "source_organization",
            "hut_type",
        )

        # Apply filters
        if hut_ids is not None:
            availability_qs = availability_qs.filter(hut_id__in=hut_ids)
        if hut_slugs is not None:
            availability_qs = availability_qs.filter(hut__slug__in=hut_slugs)
        if source is not None:
            availability_qs = availability_qs.filter(source_organization__slug=source)
        if source_ids is not None:
            availability_qs = availability_qs.filter(source_id__in=source_ids)

        # Group availability data by hut
        hut_bookings_map = defaultdict(list)
        hut_data_map = {}

        for avail in availability_qs.order_by("hut_id", "availability_date"):
            hut_id = avail.hut_id

            # Store hut data (only once per hut)
            if hut_id not in hut_data_map:
                hut_data_map[hut_id] = {
                    "id": avail.hut.id,
                    "slug": avail.hut.slug,
                    "location": avail.hut.location,
                    "source_id": avail.source_id,
                    "source": avail.source_organization.slug,
                }

            # Add booking entry
            booking = HutBookingSchema(
                link=avail.link,
                date=avail.availability_date,
                reservation_status=avail.reservation_status,
                free=avail.free,
                total=avail.total,
                free_tolerance=avail.free_tolerance or 0,
                occupancy_percent=avail.occupancy_percent,
                occupancy_steps=avail.occupancy_steps,
                occupancy_status=avail.occupancy_status,
                hut_type=avail.hut_type.slug if avail.hut_type else "unknown",
            )
            hut_bookings_map[hut_id].append(booking)

        # Build result list
        results = []
        for hut_id, bookings_list in hut_bookings_map.items():
            hut_info = hut_data_map[hut_id]

            # Determine link (use first booking's link or empty)
            link = bookings_list[0].link if bookings_list else ""

            # Build HutBookingsSchema
            # Note: hut_id field has alias="id", so we pass id= instead of hut_id=
            hut_bookings = HutBookingsSchema(
                id=hut_info["id"],
                slug=hut_info["slug"],
                source_id=hut_info["source_id"],
                source=hut_info["source"],
                days=days,
                link=link,
                start_date=start_date,
                bookings=bookings_list,
                location=hut_info["location"],
            )
            results.append(hut_bookings)

        return results

    def organizations_query(
        self,
        organization: str | Organization | None = None,
        annotate: bool = True,
    ) -> models.QuerySet[Organization]:
        if isinstance(organization, Organization):
            organization = organization.slug
        org_q = self.org_set
        if isinstance(organization, str):
            org_q = org_q.filter(slug=organization)
        else:
            org_q = org_q.all()
        if annotate:
            org_q = org_q.annotate(
                logo_url=Concat(
                    Value(settings.MEDIA_URL),
                    F("logo"),
                    output_field=models.CharField(),
                ),
                props=F("details__props"),
                source_id=F("details__source_id"),
            )
        org_q = org_q.order_by("order")
        return org_q

    # TODO: improve
    #  - create pydantic schema
    #  - maybe not needed ad use source?? (but probably prefered to separate it)
    #  - filter by organization slug or model
    def view_organizations(self, organization: str | Organization | None = None):
        orgs = []

        # # without annotation -- at the moment many queries
        # org_q = self.organizations.select_related("details")
        # org_q = org_q.prefetch_related(
        #     models.Prefetch("organizations", queryset=self.organizations.through.objects.all(), to_attr="details")
        # )
        # org_q = self.organizations_query(organization=organization, annotate=False)
        # for org in org_q:
        #     details = org.details.first()
        #     lang = get_language() or settings.LANGUAGE_CODE
        #     link_pattern = org.link_hut_pattern
        #     _tmpl = Environment().from_string(link_pattern)
        #     link = _tmpl.render(lang=lang, slug=self.slug, id=details.source_id, props=details.props, config=org.config)
        #     org_d = {}
        #     org_d["logo"] = org.logo.url
        #     org_d["config"] = org.config
        #     org_d["link_hut_pattern"] = org.link_hut_pattern
        #     org_d["name"] = org.name_i18n
        #     org_d["fullname"] = org.fullname_i18n
        #     org_d["url"] = org.url_i18n
        #     org_d["link"] = link

        #     orgs.append(EasyDict(**org_d))
        # return orgs

        ### with annotation -- at the moment many queries
        org_q = self.organizations_query(organization=organization)
        organizations = org_q.values(
            "name_i18n",
            "fullname_i18n",
            "config",
            "link_hut_pattern",
            "url_i18n",
            "logo_url",
            "props",
            "source_id",
        )

        for org in organizations:
            lang = get_language() or settings.LANGUAGE_CODE
            org["link"] = render_link_pattern(
                org.get("link_hut_pattern", ""),
                slug=self.slug,
                source_id=org.get("source_id"),
                props=org.get("props"),
                config=org.get("config"),
                lang=lang,
            )
            # link = _tmpl.render(lang=lang, config=config, slug=self.slug, id=source_id, props=props)
            org["logo"] = org["logo_url"]
            org["name"] = org["name_i18n"]
            org["fullname"] = org["fullname_i18n"]
            org["url"] = org["url_i18n"]

            orgs.append(EasyDict(**org))
        return orgs

    def create_unique_slug_name(
        self,
        hut_name: str,
        max_length: int = 25,
        min_length: int = 5,
        attempts: int = 10,
    ) -> str:
        orig_slug = guess_slug_name(
            hut_name=hut_name, max_length=max_length, min_length=min_length
        )
        slug = orig_slug
        cnt = 1
        while Hut.objects.filter(slug=slug).count() and cnt < attempts:  # slug exists
            slug = f"{orig_slug}{cnt}"
            cnt += 1
        return slug
