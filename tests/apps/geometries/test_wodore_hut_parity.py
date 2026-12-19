"""Hut → place parity in the wodore import.

Accommodation/hut detail sheets are served from the geoplace API (the
huts model is on its way out), so the import must carry what the hut
sheet showed: the description per language, the website link, the hut's
images, and bed counts that reach the API. Pinned here per step: create,
re-import (idempotent), the hand-edit shields, and the robustness the
run needs on real data (unvalidated hut URLs, one failing step).
"""

import io
import pathlib
from typing import Any

import pytest
import yaml
from hut_services import LocationSchema

from tests.factories import GeoPlaceFactory
from tests.factories.huts import HutFactory

from django.conf import settings
from django.core.management import call_command
from django.test import Client
from django.utils.translation import get_language

import server.apps.organizations
from server.apps.categories.models import Category
from server.apps.external_links.models import ExternalLink
from server.apps.geometries.management.commands.import_geoplaces import Command
from server.apps.geometries.models import (
    GeoPlace,
    GeoPlaceCategory,
    GeoPlaceExternalLink,
    GeoPlaceImageAssociation,
    GeoPlaceOperation,
    GeoPlaceSourceAssociation,
    UpdatePolicy,
)
from server.apps.geometries.pinning import place_has_visible_pins
from server.apps.geometries.presenters import extra_with_capacity
from server.apps.geometries.schemas import (
    GeoPlaceBaseInput,
    PlaceTypeInput,
    SourceInput,
)
from server.apps.huts.models import Hut, HutImageAssociation, HutOrganizationAssociation
from server.apps.images.models import Image
from server.apps.licenses.models import License
from server.apps.organizations.links import object_link, render_link_pattern
from server.apps.organizations.models import Organization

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


def _mode(slug: str) -> Category:
    return Category.objects.get(slug=slug, parent__slug="mode")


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


class TestSources:
    """The hut's listing organizations become place sources with their links."""

    HRS = "https://www.alpsonline.org/reservation/calendar?hut_id={{id}}&lang={{lang}}"
    OSM = "https://www.openstreetmap.org/node/{{id}}"

    @staticmethod
    def _listing(slug: str, pattern: str, *, public: bool = True) -> Organization:
        organization, _created = Organization.objects.get_or_create(
            slug=slug, defaults={"name": slug}
        )
        organization.name = slug
        organization.fullname = f"{slug} (full name)"
        organization.link_hut_pattern = pattern
        organization.is_public = public
        organization.save()
        return organization

    @staticmethod
    def _rows(place: GeoPlace) -> dict[str, GeoPlaceSourceAssociation]:
        return {
            row.organization.slug: row
            for row in GeoPlaceSourceAssociation.objects.filter(
                geo_place=place
            ).select_related("organization")
        }

    def test_the_hut_link_renderer_is_unchanged(self, hut_category: Category) -> None:
        hrs = self._listing("parity-hrs", self.HRS)
        hut = HutFactory(hut_type_open=hut_category, hut_type_closed=None)

        ref = HutOrganizationAssociation.objects.create(
            hut=hut, organization=hrs, source_id="349"
        )

        language = get_language() or settings.LANGUAGE_CODE
        assert (
            ref.link
            == f"https://www.alpsonline.org/reservation/calendar?hut_id=349&lang={language}"
        )

    def test_carried_as_protected_provenance(self, hut_category: Category) -> None:
        hrs = self._listing("parity-hrs", self.HRS)
        osm = self._listing("parity-osm", self.OSM)
        noid = self._listing("parity-noid", "https://example.org/{{id}}")
        hut = HutFactory(hut_type_open=hut_category, hut_type_closed=None)
        HutOrganizationAssociation.objects.create(
            hut=hut, organization=hrs, source_id="349", props={"season": "summer"}
        )
        HutOrganizationAssociation.objects.create(
            hut=hut, organization=osm, source_id="8857192925"
        )
        HutOrganizationAssociation.objects.create(hut=hut, organization=noid)

        _import()
        again = _import("--update")  # idempotent

        assert "already claims" not in again.getvalue()
        rows = self._rows(_place(hut))
        # the import's own identity row + every listing with an id
        assert set(rows) == {"wodore", "parity-hrs", "parity-osm"}
        for slug in ("parity-hrs", "parity-osm"):
            assert (rows[slug].update_policy, rows[slug].delete_policy) == (
                "protected",
                "keep",
            )
        assert rows["parity-hrs"].source_id == "349"
        assert rows["parity-hrs"].source_props == {"season": "summer"}
        assert rows["parity-hrs"].extra == {"carried_from": "hut"}  # the marker
        assert rows["wodore"].source_id == hut.slug  # untouched

    def test_another_importers_row_is_left_alone(self, hut_category: Category) -> None:
        osm = self._listing("parity-osm", self.OSM)
        hut = HutFactory(hut_type_open=hut_category, hut_type_closed=None)
        _import()  # the place exists before the hut gets that source
        own = GeoPlaceSourceAssociation.objects.create(
            geo_place=_place(hut),
            organization=osm,
            source_id="node/1",
            update_policy=UpdatePolicy.AUTO_PROTECT.value,
        )
        HutOrganizationAssociation.objects.create(
            hut=hut, organization=osm, source_id="8857192925"
        )

        _import("--update")

        own.refresh_from_db()
        assert (own.source_id, own.update_policy) == ("node/1", "auto_protect")
        assert not (own.extra or {}).get("carried_from")  # not ours to touch
        assert (
            GeoPlaceSourceAssociation.objects.filter(
                geo_place=_place(hut), organization=osm
            ).count()
            == 1
        )

    def test_an_id_claimed_by_another_place_is_skipped(
        self, hut_category: Category
    ) -> None:
        osm = self._listing("parity-osm", self.OSM)
        GeoPlaceSourceAssociation.objects.create(
            geo_place=GeoPlaceFactory(), organization=osm, source_id="8857192925"
        )
        hut = HutFactory(hut_type_open=hut_category, hut_type_closed=None, url=WEBSITE)
        HutOrganizationAssociation.objects.create(
            hut=hut, organization=osm, source_id="8857192925"
        )

        out = _import()

        place = _place(hut)
        assert "parity-osm" not in self._rows(place)
        assert "another place already claims that id" in out.getvalue()
        assert set(_links(place)) == {WEBSITE}  # the run went on

    def test_api_sources_carry_the_link(
        self, hut_category: Category, client: Client
    ) -> None:
        hrs = self._listing("parity-hrs", self.HRS)
        private = self._listing(
            "parity-wikidata", "https://www.wikidata.org/wiki/{{id}}", public=False
        )
        # the hut sheet orders its source buttons by ``Organization.order``
        Organization.objects.filter(slug="parity-hrs").update(order=20)
        Organization.objects.filter(slug="parity-wikidata").update(order=5)
        hut = HutFactory(hut_type_open=hut_category, hut_type_closed=None)
        HutOrganizationAssociation.objects.create(
            hut=hut, organization=hrs, source_id="349"
        )
        HutOrganizationAssociation.objects.create(
            hut=hut, organization=private, source_id="Q805816"
        )
        _import()

        data = client.get(f"/v1/geo/places/{_place(hut).slug}", {"lang": "en"}).json()
        sources = {item["source"]["slug"]: item for item in data["sources"]}

        assert sources["parity-hrs"]["link"] == (
            "https://www.alpsonline.org/reservation/calendar?hut_id=349&lang=en"
        )
        assert sources["parity-hrs"]["source_id"] == "349"
        assert sources["parity-hrs"]["source"] == {
            "slug": "parity-hrs",
            "name": "parity-hrs",
            "fullname": "parity-hrs (full name)",
            # the model's placeholder logo, as an absolute URL
            "logo": f"http://testserver{settings.MEDIA_URL}{hrs.logo}",
            "public": True,
        }
        assert sources["parity-wikidata"]["source"]["public"] is False
        assert (
            sources["parity-wikidata"]["link"]
            == "https://www.wikidata.org/wiki/Q805816"
        )
        assert (
            "link" not in sources["wodore"]
        )  # a general page, not a link to this place
        order = [item["source"]["slug"] for item in data["sources"]]
        assert order.index("parity-wikidata") < order.index("parity-hrs")  # by order

    def test_a_corrected_id_reaches_the_carried_row(
        self, hut_category: Category
    ) -> None:
        hrs = self._listing("parity-hrs", self.HRS)
        hut = HutFactory(hut_type_open=hut_category, hut_type_closed=None)
        ref = HutOrganizationAssociation.objects.create(
            hut=hut, organization=hrs, source_id="349"
        )
        _import()

        HutOrganizationAssociation.objects.filter(pk=ref.pk).update(source_id="350")
        _import("--update")

        row = self._rows(_place(hut))["parity-hrs"]
        assert (row.source_id, row.extra) == ("350", {"carried_from": "hut"})

    def test_a_corrected_id_claimed_elsewhere_keeps_the_old_one(
        self, hut_category: Category
    ) -> None:
        hrs = self._listing("parity-hrs", self.HRS)
        GeoPlaceSourceAssociation.objects.create(
            geo_place=GeoPlaceFactory(), organization=hrs, source_id="350"
        )
        hut = HutFactory(hut_type_open=hut_category, hut_type_closed=None)
        ref = HutOrganizationAssociation.objects.create(
            hut=hut, organization=hrs, source_id="349"
        )
        _import()

        HutOrganizationAssociation.objects.filter(pk=ref.pk).update(source_id="350")
        out = _import("--update")

        assert self._rows(_place(hut))["parity-hrs"].source_id == "349"
        assert "another place already claims that id" in out.getvalue()

    def test_osm_link_for_both_id_formats(
        self, hut_category: Category, client: Client
    ) -> None:
        """Hut rows carry ``<id>`` + ``props.osm_type``; the OSM importer ``node/<id>``."""
        osm = Organization.objects.get(slug="osm")
        hut = HutFactory(hut_type_open=hut_category, hut_type_closed=None)
        HutOrganizationAssociation.objects.create(
            hut=hut, organization=osm, source_id="123", props={"osm_type": "node"}
        )
        _import()
        imported = GeoPlaceFactory(is_active=True, is_public=True)  # importer-shaped
        GeoPlaceSourceAssociation.objects.create(
            geo_place=imported, organization=osm, source_id="node/456"
        )

        links = {}
        for place in (_place(hut), imported):
            data = client.get(f"/v1/geo/places/{place.slug}", {"lang": "en"}).json()
            links[place.slug] = next(
                item["link"]
                for item in data["sources"]
                if item["source"]["slug"] == "osm"
            )

        assert links == {
            _place(hut).slug: "https://www.openstreetmap.org/node/123",
            imported.slug: "https://www.openstreetmap.org/node/456",
        }

    def test_link_can_be_selected_with_sparse_fieldsets(
        self, hut_category: Category, client: Client
    ) -> None:
        hrs = self._listing("parity-hrs", self.HRS)
        hut = HutFactory(hut_type_open=hut_category, hut_type_closed=None)
        HutOrganizationAssociation.objects.create(
            hut=hut, organization=hrs, source_id="349"
        )
        _import()
        slug = _place(hut).slug
        expected = "https://www.alpsonline.org/reservation/calendar?hut_id=349&lang=en"

        detail = client.get(
            f"/v1/geo/places/{slug}", {"lang": "en", "fields[sources]": "source,link"}
        )
        search = client.get(
            "/v1/geo/places/search",
            {"q": hut.name, "lang": "en", "fields[sources]": "source,link"},
        )

        # valid on every entry — also where the identity source carries no link
        assert detail.status_code == 200
        assert search.status_code == 200
        by_slug = {item["source"]["slug"]: item for item in detail.json()["sources"]}
        # ``source`` stays whole (it is the selected member); ``source_id`` is narrowed away
        assert set(by_slug["parity-hrs"]) == {"source", "link"}
        assert by_slug["parity-hrs"]["link"] == expected
        assert "link" not in by_slug["wodore"]
        mine = [row for row in search.json() if row["slug"] == slug]
        assert [
            item["link"]
            for item in mine[0]["sources"]
            if item["source"]["slug"] == "parity-hrs"
        ] == [expected]  # the list endpoints render in the requested language
        nearby = client.get(
            "/v1/geo/places/nearby",
            {
                "lat": str(_place(hut).location.y),
                "lon": str(_place(hut).location.x),
                "lang": "en",
                "fields[sources]": "source,link",
            },
        )
        assert nearby.status_code == 200
        assert [
            item["link"]
            for row in nearby.json()
            if row["slug"] == slug
            for item in row["sources"]
            if item["source"]["slug"] == "parity-hrs"
        ] == [expected]

    def test_an_unknown_source_field_is_still_rejected(
        self, hut_category: Category, client: Client
    ) -> None:
        hut = HutFactory(hut_type_open=hut_category, hut_type_closed=None)
        _import()

        response = client.get(
            f"/v1/geo/places/{_place(hut).slug}",
            {"lang": "en", "fields[sources]": "source,bogus"},
        )

        assert response.status_code == 400

    def test_only_a_project_language_reaches_the_link(
        self, hut_category: Category, client: Client
    ) -> None:
        """The ``lang`` query pattern is not anchored — never template-render it raw."""
        hrs = self._listing("parity-hrs", self.HRS)
        hut = HutFactory(hut_type_open=hut_category, hut_type_closed=None)
        HutOrganizationAssociation.objects.create(
            hut=hut, organization=hrs, source_id="349"
        )
        _import()

        data = client.get(
            f"/v1/geo/places/{_place(hut).slug}", {"lang": "xx&evil=1de"}
        ).json()

        link = next(
            item["link"]
            for item in data["sources"]
            if item["source"]["slug"] == "parity-hrs"
        )
        assert link == (
            "https://www.alpsonline.org/reservation/calendar"
            f"?hut_id=349&lang={settings.LANGUAGE_CODE}"
        )


def _fixture_patterns() -> list[tuple[str, str, dict[str, Any]]]:
    """(slug, link_hut_pattern, config) of every organization that has a pattern."""
    fixture = (
        pathlib.Path(server.apps.organizations.__file__).parent
        / "fixtures"
        / "organizations.yaml"
    )
    rows = yaml.safe_load(fixture.read_text())
    return [
        (
            row["fields"]["slug"],
            row["fields"]["link_hut_pattern"],
            row["fields"].get("config") or {},
        )
        for row in rows
        if row["fields"].get("link_hut_pattern")
    ]


@pytest.mark.parametrize(
    ("slug", "pattern", "config"),
    _fixture_patterns(),
    ids=[slug for slug, _pattern, _config in _fixture_patterns()],
)
def test_every_fixture_pattern_renders_in_the_sandbox(
    slug: str, pattern: str, config: dict[str, Any]
) -> None:
    """The link templates are org-admin configured and sandboxed — none may break."""
    render_link_pattern(  # must not raise
        pattern,
        slug=slug,
        source_id="1",
        props={"osm_type": "node", "slug": "x"},
        config=config,
        lang="de",
    )


def _link(
    pattern: str,
    *,
    slug: str = "org",
    source_id: str | None = "1",
    props: Any = None,  # deliberately not always a mapping
    config: Any = None,
    lang: str = "en",
) -> str | None:
    return object_link(
        pattern, slug=slug, source_id=source_id, props=props, config=config, lang=lang
    )


class TestLinkRenderer:
    """``object_link``: the organization's link to one object, or None."""

    def test_a_general_page_is_not_a_source_link(self) -> None:
        assert _link("https://example.org/huts/") is None
        assert _link("https://wodore.com/huts/{{props.slug}}") is None  # no props

    def test_links_that_depend_on_the_object(self) -> None:
        assert (
            _link(
                "https://www.alpsonline.org/reservation/calendar?hut_id={{id}}&lang={{lang}}",
                source_id="349",
            )
            == "https://www.alpsonline.org/reservation/calendar?hut_id=349&lang=en"
        )
        assert (
            _link(
                "https://wodore.com/huts/{{props.slug}}",
                props={"slug": "baltschiederklause"},
            )
            == "https://wodore.com/huts/baltschiederklause"
        )
        sac = "https://www.sac-cas.ch/{{lang}}/huetten/{{config.section}}/{{id}}"
        assert _link(sac, config={"section": "bluemlisalp"}, lang="de") == (
            "https://www.sac-cas.ch/de/huetten/bluemlisalp/1"
        )
        assert _link(sac, config={"section": "bluemlisalp"}, lang="fr") == (
            "https://www.sac-cas.ch/fr/huetten/bluemlisalp/1"
        )

    def test_without_id_or_pattern(self) -> None:
        assert _link("https://example.org/{{id}}", source_id="") is None
        assert _link("", source_id="1") is None

    def test_a_broken_pattern_is_no_link_never_an_error(self) -> None:
        # a config key the organization does not carry
        assert _link("https://example.org/{{config.house.get(lang, 'de')}}") is None
        # a syntax error
        assert _link("https://example.org/{{id") is None
        # JSON that is not an object is an empty context, not a crash
        assert _link("https://example.org/{{id}}", props=["a"], config="b") == (
            "https://example.org/1"
        )


class TestLegacyKindRow:
    """Places that predate mode classifiers carry their ``hut`` row without a
    mode (the kind-fk anchor) — staging's state for every hut place."""

    @staticmethod
    def _legacy(place: GeoPlace, category: Category) -> None:
        GeoPlaceCategory.objects.filter(geo_place=place, category=category).update(
            classifier=None
        )
        GeoPlaceOperation.objects.filter(geo_place=place).delete()

    def test_reimport_adopts_the_modeless_row(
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
        self._legacy(place, hut_category)

        _import("--update")

        assert (
            GeoPlaceCategory.objects.filter(
                geo_place=place, category=hut_category
            ).count()
            == 1
        )  # adopted, not duplicated
        data = client.get(f"/v1/geo/places/{place.slug}", {"lang": "en"}).json()
        assert data["kind"]["classifier"] == "mode.standard"
        assert data["kind"]["extra"] == {"capacity": 71}
        # the reduced type keeps its own row and capacity
        assert [c["extra"] for c in data["categories"] if c["slug"] == "selfhut"] == [
            {"capacity": 10}
        ]

        before = sorted(
            GeoPlaceCategory.objects.filter(geo_place=place).values_list(
                "pk", "modified"
            )
        )
        _import("--update")  # a second run is a no-op
        assert (
            sorted(
                GeoPlaceCategory.objects.filter(geo_place=place).values_list(
                    "pk", "modified"
                )
            )
            == before
        )

    def test_reimport_folds_an_already_stacked_legacy_row(
        self, hut_category: Category, reduced_category: Category, client: Client
    ) -> None:
        """An earlier run stacked a mode-less row next to the classified one."""
        hut = HutFactory(
            hut_type_open=hut_category,
            hut_type_closed=reduced_category,
            capacity_open=71,
            capacity_closed=10,
        )
        _import()
        place = _place(hut)
        GeoPlaceCategory.objects.create(  # what staging carries today
            geo_place=place,
            category=hut_category,
            classifier=None,
            extra={"note": "curator text"},
        )

        _import("--update")

        rows = GeoPlaceCategory.objects.filter(geo_place=place, category=hut_category)
        assert rows.count() == 1  # the duplicate is gone …
        assert (
            rows.get().classifier_id == _mode("standard").pk
        )  # … the classified one stays
        data = client.get(f"/v1/geo/places/{place.slug}", {"lang": "en"}).json()
        assert data["kind"]["extra"] == {  # non-schema extras carried over
            "note": "curator text",
            "capacity": 71,
        }

    def test_api_prefers_the_classified_row_while_both_exist(
        self, hut_category: Category, reduced_category: Category, client: Client
    ) -> None:
        """Before a re-import: the classified row must win over the legacy one."""
        hut = HutFactory(
            hut_type_open=hut_category,
            hut_type_closed=reduced_category,
            capacity_open=71,
            capacity_closed=10,
        )
        _import()
        place = _place(hut)
        self._legacy(place, hut_category)  # the legacy row, first-created
        GeoPlaceCategory.objects.create(  # what the old update path stacked
            geo_place=place, category=hut_category, classifier=_mode("standard")
        )
        GeoPlaceOperation.objects.create(
            geo_place=place, mode=_mode("standard"), capacity=71
        )

        data = client.get(f"/v1/geo/places/{place.slug}", {"lang": "en"}).json()

        assert data["kind"]["classifier"] == "mode.standard"
        assert data["kind"]["extra"] == {"capacity": 71}
        search = client.get(
            "/v1/geo/places/search",
            {"q": hut.name, "lang": "en", "fields[places]": "slug,kind"},
        ).json()
        mine = [row for row in search if row["slug"] == place.slug]
        assert [row["kind"]["extra"] for row in mine] == [{"capacity": 71}]

    @staticmethod
    def _plain_claim(hut: Hut, hut_category: Category, *, classified: bool) -> None:
        """A source re-claims the place's category — without a mode (OSM,
        geonames style), optionally next to the classified spec."""
        types: list[str | PlaceTypeInput] = [hut_category.identifier]
        if classified:
            types.append(
                PlaceTypeInput(
                    identifier=hut_category.identifier, classifier="mode.standard"
                )
            )
        GeoPlace.update_or_create(
            schema=GeoPlaceBaseInput(
                name="Plain claim",
                location=LocationSchema(lon=8.0, lat=46.5),
                country_code="CH",
                importance=80,
                place_type_identifiers=types,
            ),
            from_source=SourceInput(slug="wodore", source_id=hut.slug),
        )

    @staticmethod
    def _rows(place: GeoPlace, category: Category) -> list[tuple[int, int | None]]:
        return sorted(
            GeoPlaceCategory.objects.filter(
                geo_place=place, category=category
            ).values_list("pk", "classifier_id")
        )

    def test_a_modeless_spec_keeps_its_row_next_to_the_classified_one(
        self, hut_category: Category, reduced_category: Category
    ) -> None:
        """A schema claiming the category both plainly and under a mode must
        not make the two specs delete and recreate the mode-less row on
        every run (review finding: the classified spec adopted or folded
        the plain spec's row, which the plain spec then recreated)."""
        hut = HutFactory(hut_type_open=hut_category, hut_type_closed=reduced_category)
        _import()
        place = _place(hut)
        self._legacy(place, hut_category)  # the mode-less row, as on staging

        self._plain_claim(hut, hut_category, classified=True)
        after_first = self._rows(place, hut_category)
        self._plain_claim(hut, hut_category, classified=True)

        assert len(after_first) == 2  # the plain row stays, the classified one is added
        assert self._rows(place, hut_category) == after_first  # no churn

    def test_a_plain_claim_stacks_no_modeless_duplicate(
        self, hut_category: Category, reduced_category: Category
    ) -> None:
        hut = HutFactory(hut_type_open=hut_category, hut_type_closed=reduced_category)
        _import()  # the place carries `hut` under mode.standard

        self._plain_claim(hut, hut_category, classified=False)
        self._plain_claim(hut, hut_category, classified=False)

        assert self._rows(_place(hut), hut_category) == [
            (
                GeoPlaceCategory.objects.get(
                    geo_place=_place(hut), category=hut_category
                ).pk,
                _mode("standard").pk,
            )
        ]
