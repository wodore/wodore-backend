import io
import logging
import os
import time
import uuid

import requests
from colorfield.fields import ColorField
from hut_services import LicenseSchema, PhotoSchema, TranslationSchema
from PIL import Image as PILImage
from pydantic_string_url import HttpUrl

from model_utils.fields import (
    MonitorField,
)
from modeltrans.fields import TranslationField

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.postgres.indexes import GinIndex
from django.core.files.base import ContentFile
from django.db import IntegrityError, models
from django.utils.safestring import mark_safe
from django.utils.timezone import make_aware
from django.utils.translation import gettext_lazy as _

# from imagefocus import ImageFocusField
from server.apps.images.transfomer import ImagorImage
from server.apps.licenses.models import License
from server.apps.meta_image_field.fields import MetaImageField
from server.apps.meta_image_field.schema import MetaImageSchema
from server.apps.organizations.models import Organization
from server.apps.utils.fields import MonitorFields
from server.core.managers import BaseMutlilingualManager
from server.core.models import TimeStampedModel
from server.core.storage import hashed_media_storage

# from .forms import CustomImageField
User = get_user_model()


class _ReviewStatusChoices(models.TextChoices):
    pending = "pending", _("pending")
    approved = "approved", _("approved")
    disabled = "disabled", _("disabled")
    rejected = "rejected", _("rejected")


class ImageTag(TimeStampedModel):
    i18n = TranslationField(fields=("name",))
    name_i18n: str
    objects = BaseMutlilingualManager()

    slug = models.SlugField(
        max_length=50, unique=True, verbose_name=_("Slug"), blank=False
    )
    name = models.TextField(max_length=50, verbose_name=_("Name"), blank=False)

    color = ColorField(
        verbose_name=_("Color"),
        help_text=_("color as hex number with #"),
        default="#4B8E43",
    )

    class Meta:
        verbose_name = _("Image Tag")
        ordering = ("slug",)
        indexes = (GinIndex(fields=["i18n"]),)

    def __str__(self) -> str:
        return str(self.slug)


class Image(TimeStampedModel):
    # TODO:
    # add size field
    # add long caption or something ..
    i18n = TranslationField(fields=("caption",))
    caption_i18n: str
    objects = BaseMutlilingualManager()
    ReviewStatusChoices = _ReviewStatusChoices

    # TODO: TAGS!!

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)  # type: ignore  # custom pk: Django idiom redeclares Model.id

    image = MetaImageField(
        # Content-hashed storage: media is immutable-cached, a URL must
        # never change content (server.core.storage) — covers admin
        # re-downloads under upstream filenames; the uuid4 upload path
        # is already unique-per-upload and merely dedupes now.
        storage=hashed_media_storage,
        upload_to="images/",
        meta_field="image_meta",
        blank=True,
        help_text=_(
            "Local image file. Pinned external images have no local file — "
            "they are served from the source URL through imagor and can be "
            "localized later via 'Download raw'."
        ),
    )
    image_meta = models.JSONField(
        blank=True, null=True, verbose_name=_("Image Metadata")
    )
    is_active = models.BooleanField(
        default=True,
        db_index=True,
        verbose_name=_("Active"),
        help_text=_("Only shown to admin if not active"),
    )
    license = models.ForeignKey(License, on_delete=models.CASCADE)
    author = models.CharField(
        max_length=255, default="", blank=True, null=True, verbose_name=_("Author")
    )
    author_url = models.URLField(
        blank=True, max_length=1000, null=True, default="", verbose_name=_("Author URL")
    )
    caption = models.TextField(
        max_length=400,
        verbose_name=_("Caption"),
        blank=True,
        default="",
        help_text=_(
            "Optional. Pinned external images default to a cleaned-up file name."
        ),
    )
    tags = models.ManyToManyField(
        ImageTag, related_name="images", verbose_name=_("Tags"), blank=True
    )
    review_comment = models.TextField(
        verbose_name=_("Review Comment"), blank=True, default=""
    )

    capture_date = models.DateTimeField(
        verbose_name=_("Capture Date"), blank=True, null=True
    )
    granted_date = MonitorFields(
        monitors=["granted_by_anonym", "granted_by_user"],
        verbose_name=_("Granted Date"),
    )
    granted_by_anonym = models.CharField(
        max_length=255,
        blank=True,
        null=True,
        default="",
        verbose_name=_("Granted By (Anonym)"),
        help_text=_("E-mail or name of the granted person"),
    )
    granted_by_user = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        blank=True,
        null=True,
        verbose_name=_("Granted By (User)"),
        related_name="image_granted_set",
    )
    uploaded_date = MonitorField(monitor="image", verbose_name=_("Uploaded Date"))
    uploaded_by_anonym = models.CharField(
        max_length=255,
        blank=True,
        null=True,
        default="",
        verbose_name=_("Uploaded By (Anonym)"),
        help_text=_("E-mail or name of the anonymous uploader"),
    )
    uploaded_by_user = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        blank=True,
        null=True,
        verbose_name=_("Uploaded By (User)"),
        related_name="image_uploaded_set",
    )
    source_url = models.URLField(
        blank=True, max_length=1000, null=True, default="", verbose_name=_("Source URL")
    )
    source_url_raw = models.URLField(
        blank=True,
        max_length=1000,
        null=True,
        default="",
        verbose_name=_("Source URL to raw image"),
    )
    source_ident = models.CharField(
        max_length=512,
        default="",
        blank=True,
        null=True,
        verbose_name=_("Source Identification"),
    )
    source_org = models.ForeignKey(
        Organization,
        on_delete=models.SET_NULL,
        blank=True,
        null=True,
        verbose_name=_("Source Organization"),
    )

    review_status = models.CharField(
        max_length=12,
        choices=ReviewStatusChoices.choices,
        default=ReviewStatusChoices.approved,
        verbose_name=_("Review status"),
    )
    provider_synced_at = models.DateTimeField(
        blank=True,
        null=True,
        verbose_name=_("Provider Synced At"),
        help_text=_("Last refresh from the external provider."),
    )
    phash = models.CharField(
        max_length=16,
        blank=True,
        null=True,
        db_index=True,
        verbose_name=_("Perceptual Hash"),
        help_text=_(
            "64-bit dHash (hex) of the cached thumbnail — near-duplicates "
            "sit within a small Hamming distance."
        ),
    )
    thumbhash = models.CharField(
        max_length=50,
        blank=True,
        null=True,
        verbose_name=_("ThumbHash"),
        help_text=_(
            "Compact placeholder encoding (~30 chars, computed by imagor) served "
            "response so clients can render instant placeholders."
        ),
    )
    quality_score = models.PositiveSmallIntegerField(
        blank=True,
        null=True,
        db_index=True,
        verbose_name=_("Quality Score"),
        help_text=_(
            "Technical image quality 0–100 (blur, exposure, contrast, "
            "resolution) — computed, not curated."
        ),
    )

    class Meta:
        verbose_name = _("Image")
        ordering = ("created",)
        indexes = (GinIndex(fields=["i18n"]),)
        constraints = (
            models.CheckConstraint(
                name="%(app_label)s_%(class)s_review_status_valid",
                condition=models.Q(review_status__in=_ReviewStatusChoices.values),
            ),
            # Pins dedupe by source_ident ("<provider>:<source_id>",
            # server.apps.geometries.pinning). Partial: uploads/imports without
            # a source ident keep ""/NULL and stay unconstrained. Closes the
            # create race between the request-path write-through, the django-q2
            # refresh and the geoimages_pin sweeps, whose twins made every
            # later get_or_create raise MultipleObjectsReturned (Sentry
            # 155850205, hut cedullo).
            models.UniqueConstraint(
                name="%(app_label)s_%(class)s_source_ident_unique",
                fields=["source_ident"],
                condition=models.Q(source_ident__gt=""),
            ),
        )

    def __str__(self) -> str:
        if len(str(self.caption_i18n)) > 40:
            return str(self.caption_i18n[:40]) + " ..."
        return str(self.caption_i18n)

    def get_image_tag(self, width: int = 100, height: int = 60, radius: int = 0):  # new
        try:
            focal = self.image_meta.get("focal") if self.image_meta else None
            if focal:
                focal_str = f"{focal.get('x1', 0)}x{focal.get('y1', 0)}:{focal.get('x2', 1)}x{focal.get('y2', 1)}"
                crop_start, crop_stop = focal_str.split(":")
            else:
                # focal_str = "0x0:1x1"
                focal_str = None
                crop_start = None
                crop_stop = None
            # Pinned external images have no local file — fall back to the raw
            # source URL so admin thumbnails work for pins too.
            source = self.image if self.image else self.source_url_raw
            img = (
                ImagorImage(source)  # type: ignore  # imagor wrapper typing
                .transform(
                    size=f"{width}x{height}",
                    focal=focal_str,
                    crop_start=crop_start,
                    crop_stop=crop_stop,
                    round_corner=(radius),
                )
                .get_html()
            )
        except Exception as e:
            print(e)
            img = "Missing"
        return mark_safe(img)

    @classmethod
    def get_fields_all(cls) -> list[str]:
        return [
            "id",
            "image",
            "license",
            "caption",
            "source_url",
            "source_org",
            "is_active",
        ]

    @classmethod
    def get_fields_in(cls):
        return list(set(cls.get_fields_all()) - {"created", "modified", "id"})

    @classmethod
    def get_fields_update(cls):
        return list(set(cls.get_fields_all()) - {"created", "modified"})

    @classmethod
    def get_fields_out(cls):
        return cls.get_fields_all()

    @classmethod
    def get_fields_exclude(cls):
        return ["created", "modified"]

    @classmethod
    def create_image_from_schema(
        cls,
        photo_schema: PhotoSchema,
        path: str = "",
        default_caption: str | TranslationSchema | None = None,
        tags: list[str] | None = None,
    ) -> "Image | None":
        # Check if the image already exists based on the source.ident field
        # TODO: check if it already exists
        # source org special cases
        source_org_slug = photo_schema.source.name if photo_schema.source else None
        source_ident = ""
        if source_org_slug:
            source_ident = (
                f"{source_org_slug}-{photo_schema.source.ident}"
                if photo_schema.source and photo_schema.source.ident
                else ""
            )
            if source_org_slug == "refuges.info":
                source_org_slug = "refuges"
        else:
            source_ident = (
                photo_schema.source.ident
                if photo_schema.source and photo_schema.source.ident
                else ""
            )

        if source_ident:
            # Tolerant of legacy duplicate rows (source_ident had no unique
            # constraint — see migration 0033): resolve the canonical row
            # instead of crashing on twins; an empty ident must NOT dedupe
            # (it matched every ident-less upload ever made).
            existing = (
                cls.objects.filter(source_ident=source_ident)
                .order_by("created", "id")
                .first()
            )
            if existing is not None:
                logging.info("Image already exists, skipping...")
                return existing

        headers = {"User-Agent": settings.BOT_AGENT}
        # Download the image from the raw_url
        try:
            response = requests.get(photo_schema.raw_url, headers=headers, timeout=10)
            time.sleep(0.2)  # not too many request at once ...
            response.raise_for_status()
        except requests.exceptions.HTTPError as e:
            if e.response.status_code == 404:
                if "-originale" in photo_schema.raw_url:
                    # fix wrong url for refuges.info images
                    photo_schema.raw_url = HttpUrl(
                        str(photo_schema.raw_url).replace("-originale", "-reduite")
                    )
                    return cls.create_image_from_schema(
                        photo_schema,
                        path=path,
                        default_caption=default_caption,
                        tags=tags,
                    )
                logging.warning(
                    "Image not found: %s",
                    photo_schema.source.url
                    if photo_schema.source
                    else photo_schema.raw_url,
                )
                return None
            # Any other HTTP error (403, 5xx, ...): skip this image like the
            # cases below instead of feeding the error body to Pillow.
            logging.warning(
                "HTTP %s: %s. Skipping this one.",
                e.response.status_code,
                photo_schema.raw_url,
            )
            return None
        except requests.exceptions.ReadTimeout:
            logging.warning(
                "Read timeout: %s. Skipping this one.", photo_schema.raw_url
            )
            return None
        except requests.exceptions.ConnectionError:
            logging.warning(
                "Connection refused: %s. Sleep for 2 min.", photo_schema.raw_url
            )
            time.sleep(2 * 60)
            # try again
            return cls.create_image_from_schema(
                photo_schema, path=path, default_caption=default_caption, tags=tags
            )
        image_content = response.content

        # Determine the image type from the CONTENT, not the URL: photo URLs
        # are not always file-like (e.g. FFCAM minisite photos are
        # ".../resizer.php?filename=...jpg" — the URL suffix is .php while
        # the response body is a real image). Pillow reads the format and
        # the dimensions from the image header in one lazy open.
        try:
            pil_image = PILImage.open(io.BytesIO(image_content))
            image_format = (pil_image.format or "").upper()
            width, height = pil_image.size
        except Exception:
            logging.warning(
                "Unidentified image content from %s. Skipping this one.",
                photo_schema.raw_url,
            )
            return None

        if image_format == "JPEG":
            extension = ".jpg"
        elif image_format == "MPO":
            # Multi Picture Object: a JPEG variant (stereo/sequential capture)
            # some cameras emit — PIL serves it as JPEG; store as .jpg.
            extension = ".jpg"
        elif image_format == "PNG":
            extension = ".png"
        elif image_format == "WEBP":
            # WordPress-served photos (e.g. Prenota Rifugi) come as webp;
            # PIL and Imagor both handle it.
            extension = ".webp"
        elif not image_format:
            # could not get image type
            return None
        else:
            # Unknown-but-identified formats (BMP, GIF, TIFF, ...): a hut
            # page only needs to ship one odd photo to abort a whole import
            # run — skip the photo instead (same semantics as the
            # unidentified-content branch above).
            logging.warning(
                "Unsupported image type %s from %s. Skipping this one.",
                image_format,
                photo_schema.raw_url,
            )
            return None

        image_uuid = uuid.uuid4()
        image_file = ContentFile(
            image_content, name=os.path.join(path, f"{image_uuid}{extension}")
        )

        img_review_status = Image.ReviewStatusChoices.approved
        # Create a new Image instance
        license = LicenseSchema(slug="unkown", name="Unknown")
        for lic in photo_schema.licenses:
            license = photo_schema.licenses[0]
            if "cc" in lic.slug:
                break

        lic_slug = license.slug  # .replace(".", "p")
        review_comment = ""
        if not License.objects.filter(slug=lic_slug).exists():
            img_review_status = Image.ReviewStatusChoices.pending
            review_comment += f"- Added new license: '{lic_slug}'\n"

        # source org special cases
        if source_org_slug:
            source_org_slug = source_org_slug[:50]
            source_org = Organization.objects.get_or_create(
                slug=source_org_slug,
                defaults={"name_en": photo_schema.source.name[:100]},  # type: ignore  # dynamic attr: plugin-less inference gap
            )[0]
            if not Organization.objects.filter(slug=source_org_slug).exists():
                img_review_status = Image.ReviewStatusChoices.pending
                review_comment += f"- Added new organization: '{source_org_slug}'\n"
        else:
            source_org = None

        # tags
        tags_set = []
        for tag in set((tags or []) + (list(photo_schema.tags or []) or [])):
            tag_obj, created = ImageTag.objects.get_or_create(
                slug=tag, defaults={"name_en": tag}
            )
            if created:
                img_review_status = Image.ReviewStatusChoices.pending
                review_comment += f"- Added new tag: '{tag}'\n"
            tags_set.append(tag_obj)

        image = cls(
            id=image_uuid,
            review_status=img_review_status,
            image=image_file,
            # license=License.objects.get_or_create(slug=license.slug)[0],
            license=License.objects.get_or_create(
                slug=lic_slug,
                defaults={
                    "name_en": license.name,
                    "fullname_en": license.name,
                    "url_en": license.url,
                },
            )[0],
            source_org=source_org,
            author=photo_schema.author.name if photo_schema.author else "",
            author_url=(
                photo_schema.author.url.replace("&action=edit", "").replace(
                    "&redlink=1", ""
                )
                if photo_schema.author and photo_schema.author.url
                else ""
            ),
            source_url=photo_schema.source.url if photo_schema.source else "",
            source_url_raw=photo_schema.raw_url if photo_schema.raw_url else "",
            source_ident=source_ident,
            image_meta=MetaImageSchema(width=width, height=height).model_dump(
                exclude_none=True
            ),
            capture_date=(
                None
                if photo_schema.capture_date is None
                else (
                    photo_schema.capture_date
                    if photo_schema.capture_date.tzinfo is not None
                    else make_aware(photo_schema.capture_date)
                    if photo_schema.capture_date
                    else None
                )
            ),
        )
        image.save()  # this is needed to add the tags
        image.tags.set(tags_set)

        # Add translations
        updated = False
        for lang, text in photo_schema.caption:
            field_name = f"caption_{lang}"
            if hasattr(image, field_name) and text:
                updated = True
                setattr(image, field_name, text.strip().strip('"'))
        if not updated:
            if not default_caption:
                default_caption = (
                    os.path.basename(photo_schema.raw_url)
                    .replace(".jpg", "")
                    .replace(".png", "")
                    .replace(".jpeg", "")
                    .replace(".JPG", "")
                    .replace(".PNG", "")
                    .replace(".JPEG", "")
                    if photo_schema.raw_url is not None
                    else ""
                )
                review_comment += f"- Missing caption, use '{default_caption}' from file path instead.\n"
                img_review_status = Image.ReviewStatusChoices.pending
            if source_org_slug == "refuges":
                image.caption_fr = default_caption.strip().strip('"')  # type: ignore  # dynamic attr: plugin-less inference gap
            else:
                image.caption_de = default_caption.strip().strip('"')  # type: ignore  # dynamic attr: plugin-less inference gap
        if photo_schema.comment:
            review_comment += f"\n---\nSource Comment:\n\n{photo_schema.comment}\n"
        review_comment += f"\n---\nSource Data:\n\n```json\n{photo_schema.model_dump_json(indent=2)}\n```"
        image.review_comment = review_comment
        image.review_status = img_review_status

        try:
            # image.save()
            logging.info("Image added successfully!")
            return image
        except IntegrityError as e:
            logging.error("Error adding image %s: %s", image.caption_de, e)  # type: ignore  # dynamic attr: plugin-less inference gap
            return None
