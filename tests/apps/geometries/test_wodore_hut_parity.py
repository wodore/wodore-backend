"""Hut → place parity in the wodore import.

Accommodation/hut detail sheets are served from the geoplace API (the
huts model is on its way out), so the import must carry what the hut
sheet showed: the description per language, the website link, the hut's
images, and bed counts that reach the API. Pinned here per step: create,
re-import (idempotent), the hand-edit shields, and the robustness the
run needs on real data (unvalidated hut URLs, one failing step).
"""

import io

import pytest

from tests.factories.huts import HutFactory

from django.core.management import call_command
from django.test import Client

from server.apps.categories.models import Category
from server.apps.external_links.models import ExternalLink
from server.apps.geometries.management.commands.import_geoplaces import Command
from server.apps.geometries.models import (
    GeoPlace,
    GeoPlaceExternalLink,
    GeoPlaceImageAssociation,
    GeoPlaceSourceAssociation,
    UpdatePolicy,
)
from server.apps.geometries.pinning import place_has_visible_pins
from server.apps.geometries.presenters import extra_with_capacity
from server.apps.huts.models import Hut, HutImageAssociation
from server.apps.images.models import Image
from server.apps.licenses.models import License

pytestmark = pytest.mark.django_db

WEBSITE = "https://example.org/baltschiederklause"


@pytest.fixture(autouse=True)
def only_my_huts() -> None:
    """The test database is a dev clone — scope the import to our huts."""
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


def _links(place: GeoPlace) -> dict[str, ExternalLink]:
    rows = GeoPlaceExternalLink.objects.filter(geo_place=place).select_related(
        "external_link"
    )
    return {row.external_link.url: row.external_link for row in rows}


def _place_images(place: GeoPlace) -> dict[int, int | None]:
    return dict(
        GeoPlaceImageAssociation.objects.filter(geo_place=place).values_list(
            "image_id", "score"
        )
    )


def _image() -> Image:
    license_obj, _created = License.objects.get_or_create(
        slug="cc-by-sa-4-0", defaults={"no_publication": False}
    )
    return Image.objects.create(license=license_obj)


def _reloaded(hut: Hut) -> Hut:
    """A DB-loaded instance — ``Hut.save`` needs one."""
    return Hut.objects.get(pk=hut.pk)


def _describe(hut: Hut, **texts: str) -> Hut:
    """Set description translations (non-default languages, modeltrans)."""
    hut = _reloaded(hut)
    hut.i18n = {**(hut.i18n or {}), **{f"description_{k}": v for k, v in texts.items()}}
    hut.save()
    return hut


def _protect_links(place: GeoPlace) -> None:
    place.protected_fields = ["links"]  # what the admin's link inline records
    place.save(update_fields=["protected_fields"])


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

    def test_default_language_only(self, hut_category: Category) -> None:
        hut = HutFactory(
            hut_type_open=hut_category,
            hut_type_closed=None,
            description="Nur auf Deutsch.",
            i18n={},
        )

        _import()

        place = _place(hut)
        assert place.description == "Nur auf Deutsch."
        assert not place.i18n.get("description_en")

    def test_reimport_refreshes_unless_hand_edited(
        self, hut_category: Category
    ) -> None:
        """The admin protects the language it edited — and only that one."""
        hut = HutFactory(
            hut_type_open=hut_category,
            hut_type_closed=None,
            description="Erst.",
            i18n={"description_en": "First.", "description_fr": "Premier."},
        )
        _import()

        place = _place(hut)
        # the admin's edit path (modeltrans accessor, set like the admin form does)
        setattr(place, "description_en", "The editor's text.")  # noqa: B010
        # (modeltrans language accessor — not declared on the model class)
        place.save()
        assert "description_en" in place.protected_fields  # recorded per language

        _describe(hut, en="Second.", fr="Deuxième.")
        _import("--update")

        place.refresh_from_db()
        assert place.i18n["description_en"] == "The editor's text."  # shielded
        assert place.i18n["description_fr"] == "Deuxième."  # the others follow

    def test_served_by_the_api(self, hut_category: Category, client: Client) -> None:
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
    def test_attached_once_and_served_by_the_api(
        self, hut_category: Category, client: Client
    ) -> None:
        hut = HutFactory(hut_type_open=hut_category, hut_type_closed=None, url=WEBSITE)

        _import()
        _import("--update")

        place = _place(hut)
        link = _links(place)[WEBSITE]
        assert link.uri_kind.identifier == "uri.website"
        assert ExternalLink.objects.filter(url=WEBSITE).count() == 1

        data = client.get(f"/v1/geo/places/{place.slug}", {"lang": "en"}).json()
        assert [
            (item["uri"], item["url"], item["label"]) for item in data["links"]
        ] == [("uri.website", WEBSITE, "Website")]

    def test_shared_url_is_one_link_with_a_neutral_label(
        self, hut_category: Category
    ) -> None:
        first = HutFactory(
            hut_type_open=hut_category, hut_type_closed=None, url=WEBSITE
        )
        second = HutFactory(
            hut_type_open=hut_category, hut_type_closed=None, url=WEBSITE
        )

        _import()

        assert ExternalLink.objects.filter(url=WEBSITE).count() == 1
        link = ExternalLink.objects.get(url=WEBSITE)
        assert link.label == "Website"  # true for every place sharing it
        assert link.source is not None
        assert link.source.slug == "wodore"  # provenance for the reconciliation
        assert set(_links(_place(first))) == set(_links(_place(second))) == {WEBSITE}

    def test_no_url_no_link(self, hut_category: Category) -> None:
        hut = HutFactory(hut_type_open=hut_category, hut_type_closed=None, url="")

        _import()

        assert _links(_place(hut)) == {}

    def test_hand_curated_links_are_shielded(self, hut_category: Category) -> None:
        hut = HutFactory(hut_type_open=hut_category, hut_type_closed=None, url="")
        _import()
        place = _place(hut)
        _protect_links(place)

        loaded = _reloaded(hut)
        loaded.url = WEBSITE
        loaded.save()
        _import("--update")

        assert _links(place) == {}

    def test_unvalidated_urls_never_stop_the_run(self, hut_category: Category) -> None:
        """``Hut.url`` is only form-validated (18 bare hosts in dev)."""
        bare = HutFactory(
            hut_type_open=hut_category, hut_type_closed=None, url="www.example.org"
        )
        mail = HutFactory(
            hut_type_open=hut_category,
            hut_type_closed=None,
            url="mailto:hut@example.org",
        )
        HutFactory(
            hut_type_open=hut_category, hut_type_closed=None, url=""
        )  # sorted last
        valid = HutFactory(
            hut_type_open=hut_category,
            hut_type_closed=None,
            url="https://example.org/valid",
        )

        out = _import()

        # every hut was imported — the run did not abort on the bare host
        assert (
            GeoPlace.objects.filter(
                source_associations__organization__slug="wodore",
                source_associations__source_id__in=[bare.slug, mail.slug, valid.slug],
            ).count()
            == 3
        )
        assert set(_links(_place(bare))) == {"https://www.example.org"}  # normalized
        assert _links(_place(mail)) == {}  # not a web URL → skipped …
        assert "website link skipped" in out.getvalue()  # … and reported
        assert set(_links(_place(valid))) == {"https://example.org/valid"}

    def test_changed_url_reconciles_the_import_own_links(
        self, hut_category: Category
    ) -> None:
        hut = HutFactory(hut_type_open=hut_category, hut_type_closed=None, url=WEBSITE)
        _import()
        place = _place(hut)
        foreign = ExternalLink(url="https://example.org/other-source", label="Other")
        foreign.save(skip_health_check=True)
        GeoPlaceExternalLink.objects.create(geo_place=place, external_link=foreign)

        new_url = "https://example.org/moved"
        loaded = _reloaded(hut)
        loaded.url = new_url
        loaded.save()
        _import("--update")

        # the import's stale link is gone; another source's link stays
        assert set(_links(place)) == {new_url, "https://example.org/other-source"}
        assert ExternalLink.objects.filter(url=WEBSITE).exists()  # shared entity kept

    def test_retired_link_with_the_same_url_stays_retired(
        self, hut_category: Category, client: Client
    ) -> None:
        retired = ExternalLink(url=WEBSITE, label="retired", is_active=False)
        retired.save(skip_health_check=True)
        hut = HutFactory(hut_type_open=hut_category, hut_type_closed=None, url=WEBSITE)

        _import()

        place = _place(hut)
        assert _links(place) == {WEBSITE: retired}  # reused, not duplicated …
        data = client.get(f"/v1/geo/places/{place.slug}", {"lang": "en"}).json()
        assert "links" not in data  # … and still not served


class TestImages:
    def test_hut_images_linked_with_their_order(self, hut_category: Category) -> None:
        hut = HutFactory(hut_type_open=hut_category, hut_type_closed=None)
        first, second = _image(), _image()
        HutImageAssociation.objects.create(hut=hut, image=first, score=91)
        HutImageAssociation.objects.create(hut=hut, image=second, score=90)

        _import()

        place = _place(hut)
        assert _place_images(place) == {first.pk: 91, second.pk: 90}
        # the place's image endpoint serves these (its pins fast path)
        assert place_has_visible_pins(place)
        # … and the pin clock is stamped: the background refresh takes over
        assert place.images_pinned_at is not None

    def test_no_images_leaves_the_pin_clock_alone(self, hut_category: Category) -> None:
        hut = HutFactory(hut_type_open=hut_category, hut_type_closed=None)

        _import()

        assert _place(hut).images_pinned_at is None

    def test_reimport_is_idempotent(self, hut_category: Category) -> None:
        hut = HutFactory(hut_type_open=hut_category, hut_type_closed=None)
        HutImageAssociation.objects.create(hut=hut, image=_image(), score=91)

        _import()
        _import("--update")

        assert len(_place_images(_place(hut))) == 1

    def test_score_follows_the_hut(self, hut_category: Category) -> None:
        hut = HutFactory(hut_type_open=hut_category, hut_type_closed=None)
        image = _image()
        HutImageAssociation.objects.create(hut=hut, image=image, score=91)
        _import()

        HutImageAssociation.objects.filter(hut=hut, image=image).update(score=95)
        _import("--update")

        assert _place_images(_place(hut)) == {image.pk: 95}

    def test_place_keeps_its_gallery(self, hut_category: Category) -> None:
        """Additive on purpose: the place stands alone once the hut link goes."""
        hut = HutFactory(hut_type_open=hut_category, hut_type_closed=None)
        HutImageAssociation.objects.create(hut=hut, image=_image(), score=91)
        _import()
        place = _place(hut)

        HutImageAssociation.objects.filter(hut=hut).delete()
        _import("--update")

        assert len(_place_images(place)) == 1


class TestRunRobustness:
    def test_a_failing_step_never_stops_the_run(
        self, hut_category: Category, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        first = HutFactory(
            hut_type_open=hut_category, hut_type_closed=None, url=WEBSITE
        )
        second = HutFactory(hut_type_open=hut_category, hut_type_closed=None)
        for hut in (first, second):
            HutImageAssociation.objects.create(hut=hut, image=_image(), score=91)

        def boom(_self: Command, _place: GeoPlace, _hut: Hut) -> None:
            raise RuntimeError("boom")

        monkeypatch.setattr(Command, "_ensure_hut_links", boom)
        out = _import()

        # later huts are still imported, the other steps still ran
        assert _place_images(_place(second))
        assert place_has_visible_pins(_place(first))
        report = out.getvalue()
        assert report.count("failed: RuntimeError('boom')") == 2  # one per hut
        assert "2 parity step(s) failed" in report

    def test_protected_source_skips_the_parity_steps(
        self, hut_category: Category
    ) -> None:
        hut = HutFactory(hut_type_open=hut_category, hut_type_closed=None, url="")
        _import()
        place = _place(hut)
        GeoPlaceSourceAssociation.objects.filter(
            geo_place=place, organization__slug="wodore"
        ).update(update_policy=UpdatePolicy.PROTECTED.value)

        loaded = _reloaded(hut)
        loaded.url = WEBSITE
        loaded.save()
        HutImageAssociation.objects.create(hut=hut, image=_image(), score=91)
        _import("--update")

        assert _links(place) == {}
        assert _place_images(place) == {}


class TestBedCounts:
    def test_kind_and_reduced_type_carry_capacity(
        self, hut_category: Category, reduced_category: Category, client: Client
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
