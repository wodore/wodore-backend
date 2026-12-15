"""Hut → place parity in the wodore import.

Accommodation/hut detail sheets are served from the geoplace API (the
huts model is on its way out), so the import must carry what the hut
sheet showed: the description per language, the website link, the hut's
images, and bed counts that reach the API. Pinned here per step: create,
re-import (idempotent) and the hand-edit shields.
"""

import io

import pytest

from tests.factories.huts import HutFactory

from django.core.management import call_command

from server.apps.categories.models import Category
from server.apps.external_links.models import ExternalLink
from server.apps.geometries.models import (
    GeoPlace,
    GeoPlaceExternalLink,
    GeoPlaceImageAssociation,
)
from server.apps.geometries.pinning import place_has_visible_pins
from server.apps.geometries.presenters import extra_with_capacity
from server.apps.huts.models import Hut, HutImageAssociation
from server.apps.images.models import Image
from server.apps.licenses.models import License

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def only_my_huts() -> None:
    """The test database is a dev clone — scope the import to our hut."""
    Hut.objects.filter(is_active=True).update(is_active=False)


@pytest.fixture
def hut_category() -> Category:
    parent = Category.objects.get(slug="accommodation", parent__slug="amenity")
    category, _created = Category.objects.get_or_create(
        slug="hut", parent=parent, defaults={"name": "Hütte", "order": 50}
    )
    return category


@pytest.fixture
def reduced_category(hut_category: Category) -> Category:
    category, _created = Category.objects.get_or_create(
        slug="selfhut", parent=hut_category.parent, defaults={"name": "unattended"}
    )
    return category


def _import(*args: str) -> io.StringIO:
    out = io.StringIO()
    call_command("import_geoplaces", "-s", "wodore", *args, stdout=out)
    return out


def _place(hut: Hut) -> GeoPlace:
    return GeoPlace.objects.get(
        source_associations__organization__slug="wodore",
        source_associations__source_id=hut.slug,
    )


def _image() -> Image:
    license_obj, _created = License.objects.get_or_create(
        slug="cc-by-sa-4-0", defaults={"no_publication": False}
    )
    return Image.objects.create(license=license_obj)


def _describe(hut: Hut, **texts: str) -> Hut:
    """Set description translations on a DB-loaded hut (``Hut.save`` needs
    an instance that came from the database). modeltrans keeps the default
    language in the base field — ``texts`` are the other languages."""
    hut = Hut.objects.get(pk=hut.pk)
    hut.i18n = {**(hut.i18n or {}), **{f"description_{k}": v for k, v in texts.items()}}
    hut.save()
    return hut


def _protect(place: GeoPlace, field: str) -> GeoPlace:
    place.protected_fields = [field]
    place.save(update_fields=["protected_fields"])
    return place


class TestDescription:
    def test_written_per_language(self, hut_category: Category) -> None:
        hut = HutFactory(
            hut_type_open=hut_category,
            hut_type_closed=None,
            description="Klassische SAC-Hütte im Baltschiedertal.",
            i18n={"description_en": "  Classic SAC cabin.  "},
        )

        _import()

        place = _place(hut)
        assert place.description == "Klassische SAC-Hütte im Baltschiedertal."
        assert place.i18n["description_en"] == "Classic SAC cabin."  # stripped
        assert not place.i18n.get("description_fr")  # no text → stays unset

    def test_reimport_refreshes_unless_hand_edited(
        self, hut_category: Category
    ) -> None:
        hut = HutFactory(hut_type_open=hut_category, hut_type_closed=None)
        _import()
        _describe(hut, en="First.")
        _import("--update")
        assert _place(hut).i18n["description_en"] == "First."

        _protect(_place(hut), "description")
        _describe(hut, en="Second.")
        _import("--update")
        assert _place(hut).i18n["description_en"] == "First."

    def test_served_by_the_api(self, hut_category: Category, client) -> None:  # type: ignore[no-untyped-def]
        hut = HutFactory(
            hut_type_open=hut_category,
            hut_type_closed=None,
            i18n={"description_en": "Classic SAC cabin."},
        )
        _import()
        place = _place(hut)

        response = client.get(f"/v1/geo/places/{place.slug}", {"lang": "en"})

        assert response.status_code == 200
        assert response.json()["description"] == "Classic SAC cabin."


class TestWebsiteLink:
    URL = "https://example.org/baltschiederklause"

    def test_attached_once_and_served_by_the_api(
        self,
        hut_category: Category,
        client,  # type: ignore[no-untyped-def]
    ) -> None:
        hut = HutFactory(hut_type_open=hut_category, hut_type_closed=None, url=self.URL)

        _import()
        _import("--update")

        place = _place(hut)
        assert GeoPlaceExternalLink.objects.filter(geo_place=place).count() == 1
        link = GeoPlaceExternalLink.objects.get(geo_place=place).external_link
        assert link.url == self.URL
        assert link.uri_kind.identifier == "uri.website"
        assert ExternalLink.objects.filter(url=self.URL).count() == 1

        data = client.get(f"/v1/geo/places/{place.slug}", {"lang": "en"}).json()
        assert [(item["uri"], item["url"]) for item in data["links"]] == [
            ("uri.website", self.URL)
        ]

    def test_no_url_no_link(self, hut_category: Category) -> None:
        hut = HutFactory(hut_type_open=hut_category, hut_type_closed=None, url="")

        _import()

        assert GeoPlaceExternalLink.objects.filter(geo_place=_place(hut)).count() == 0

    def test_hand_curated_links_are_shielded(self, hut_category: Category) -> None:
        hut = HutFactory(hut_type_open=hut_category, hut_type_closed=None, url="")
        _import()
        place = _protect(_place(hut), "links")

        hut = Hut.objects.get(pk=hut.pk)  # DB-loaded: Hut.save needs it
        hut.url = self.URL
        hut.save()
        _import("--update")

        assert GeoPlaceExternalLink.objects.filter(geo_place=place).count() == 0


class TestImages:
    def test_hut_images_linked_with_their_order(self, hut_category: Category) -> None:
        hut = HutFactory(hut_type_open=hut_category, hut_type_closed=None)
        first, second = _image(), _image()
        HutImageAssociation.objects.create(hut=hut, image=first, score=91)
        HutImageAssociation.objects.create(hut=hut, image=second, score=90)

        _import()

        place = _place(hut)
        linked = dict(
            GeoPlaceImageAssociation.objects.filter(geo_place=place).values_list(
                "image_id", "score"
            )
        )
        assert linked == {first.pk: 91, second.pk: 90}
        # the place's image endpoint serves these first (its pins fast path)
        assert place_has_visible_pins(place)

    def test_reimport_is_idempotent(self, hut_category: Category) -> None:
        hut = HutFactory(hut_type_open=hut_category, hut_type_closed=None)
        HutImageAssociation.objects.create(hut=hut, image=_image(), score=91)

        _import()
        _import("--update")

        assert (
            GeoPlaceImageAssociation.objects.filter(geo_place=_place(hut)).count() == 1
        )

    def test_place_keeps_its_gallery(self, hut_category: Category) -> None:
        """Additive on purpose: the place stands alone once the hut link goes."""
        hut = HutFactory(hut_type_open=hut_category, hut_type_closed=None)
        HutImageAssociation.objects.create(hut=hut, image=_image(), score=91)
        _import()
        place = _place(hut)

        HutImageAssociation.objects.filter(hut=hut).delete()
        _import("--update")

        assert GeoPlaceImageAssociation.objects.filter(geo_place=place).count() == 1


class TestBedCounts:
    def test_kind_and_reduced_type_carry_capacity(
        self,
        hut_category: Category,
        reduced_category: Category,
        client,  # type: ignore[no-untyped-def]
    ) -> None:
        hut = HutFactory(
            hut_type_open=hut_category,
            hut_type_closed=reduced_category,
            capacity_open=71,
            capacity_closed=10,
        )
        _import()
        place = _place(hut)

        detail = client.get(f"/v1/geo/places/{place.slug}", {"lang": "en"}).json()
        # the standard-mode type is only served as `kind`
        assert detail["kind"]["slug"] == "hut"
        assert detail["kind"]["classifier"] == "mode.standard"
        assert detail["kind"]["extra"] == {"capacity": 71}
        assert [c["extra"] for c in detail["categories"] if c["slug"] == "selfhut"] == [
            {"capacity": 10}
        ]

        # kind-only projections (search/nearby) carry it too — search answers
        # with a bare list
        search = client.get(
            "/v1/geo/places/search",
            {"q": hut.name, "fields[places]": "slug,kind"},
        ).json()
        mine = [row for row in search if row["slug"] == place.slug]
        assert [row["kind"]["extra"] for row in mine] == [{"capacity": 71}]


def test_extra_with_capacity() -> None:
    assert extra_with_capacity({"capacity": 5}, 1, {1: 71}) == {"capacity": 5}
    assert extra_with_capacity({}, None, {1: 71}) == {}
    assert extra_with_capacity({"season": "summer"}, 1, {1: 0}) == {
        "season": "summer",
        "capacity": 0,
    }
    assert extra_with_capacity({}, 2, {1: 71}) == {}
