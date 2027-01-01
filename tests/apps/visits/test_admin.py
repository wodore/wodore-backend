"""Admin consumption of visit counters (spec: place-visit-counter).

Covers: the window annotations behind the sortable visits columns
(30-day and one-year windows, content-type isolation at a shared pk,
zero fallback) and the Hut / GeoPlace changelists actually sorting by them.

The isolation tests force the pk collision that made this module flaky under
pytest-randomly in CI (#632): the seed assigns pks from the sequences, so under
some test orders the seeded ``.first()`` hut and place got the SAME pk.
"""

from datetime import timedelta

import pytest

from tests.factories import GeoPlaceFactory, HutFactory

from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.db.models import Model
from django.test import Client
from django.urls import reverse
from django.utils import timezone as djtz

from server.apps.accounts.models import User
from server.apps.geometries.admin._geoplace import GeoPlaceAdmin
from server.apps.geometries.models import GeoPlace
from server.apps.huts.admin._hut import HutsAdmin
from server.apps.huts.models import Hut
from server.apps.visits.models import ObjectVisitDay, visit_window_annotation

pytestmark = pytest.mark.django_db


def _count(obj: Hut | GeoPlace, days_ago: int, n: int) -> None:
    ObjectVisitDay.objects.create(
        content_type=ContentType.objects.get_for_model(obj),
        object_id=obj.pk,
        day=djtz.now().date() - timedelta(days=days_ago),
        count=n,
    )


@pytest.fixture
def superuser(db: None):
    user = get_user_model().objects.create_superuser(  # type: ignore  # custom manager method inference gap
        email="visits-admin@example.com", password="pw"
    )
    return user


@pytest.fixture
def hut(seed_data: dict[str, int]):
    from server.apps.huts.models import Hut

    return Hut.objects.filter(is_active=True, is_public=True).first()


@pytest.fixture
def place(seed_data: dict[str, int]):
    from server.apps.geometries.models import GeoPlace

    return GeoPlace.objects.filter(is_active=True, is_public=True).first()


#: Explicit pk shared by one hut and one geoplace in ``colliding_pair`` — far
#: outside anything a session seeds or allocates from the sequences.
SHARED_PK = 90_001


@pytest.fixture
def colliding_pair(seed_data: dict[str, int]) -> tuple[Hut, GeoPlace]:
    """A hut and a geoplace with the SAME pk, each with its own counters:
    the hut 10 today and 40 a hundred days ago (only the 365d window), the
    place 7 today. The case where a ``content_type`` leak would show."""
    hut = HutFactory(pk=SHARED_PK)
    place = GeoPlaceFactory(pk=SHARED_PK)
    _count(hut, days_ago=0, n=10)  # in both windows
    _count(hut, days_ago=100, n=40)  # only in the 365d window
    _count(place, days_ago=0, n=7)  # other content type, same pk
    return hut, place


class TestWindowAnnotation:
    def test_windows_and_content_type_isolation(
        self, colliding_pair: tuple[Hut, GeoPlace]
    ):
        """Window sums, and content-type isolation where it bites: a hut and a
        geoplace sharing one pk. Each model's own-typed annotation counts only
        its own rows — the comments give what a dropped ``content_type``
        filter would read (regression guard for #632)."""
        hut, place = colliding_pair
        assert hut.pk == place.pk == SHARED_PK

        annotated_hut = Hut.objects.annotate(
            v30=visit_window_annotation(Hut, days=30),
            v365=visit_window_annotation(Hut, days=365),
        ).get(pk=SHARED_PK)
        assert annotated_hut.v30 == 10  # 17 with the place's rows mixed in
        assert annotated_hut.v365 == 50  # 10 + 40 — 57 mixed

        place_v30 = (
            GeoPlace.objects.annotate(v30=visit_window_annotation(GeoPlace, days=30))
            .values_list("v30", flat=True)
            .get(pk=SHARED_PK)
        )
        assert place_v30 == 7  # 57 with the hut's rows mixed in

    def test_annotation_is_keyed_by_content_type_and_pk(
        self, colliding_pair: tuple[Hut, GeoPlace]
    ):
        """The annotation is a function of ``(content_type, object_id)`` and
        knows nothing about the model of the outer queryset — both ways round:
        a HUT-typed annotation on the geoplace row at the shared pk is the
        hut's count, a PLACE-typed one on the hut row the place's. The pre-#632
        test asserted 0 for the first — true only while the seeded hut and
        place had distinct pks, which is what made it flaky."""
        hut, place = colliding_pair
        assert hut.pk == place.pk == SHARED_PK

        hut_visits_on_place_row = (
            GeoPlace.objects.annotate(v30=visit_window_annotation(Hut, days=30))
            .values_list("v30", flat=True)
            .get(pk=place.pk)
        )
        assert hut_visits_on_place_row == 10

        place_visits_on_hut_row = (
            Hut.objects.annotate(v30=visit_window_annotation(GeoPlace, days=30))
            .values_list("v30", flat=True)
            .get(pk=hut.pk)
        )
        assert place_visits_on_hut_row == 7

    def test_no_counters_annotate_zero(self, hut: Hut):
        from server.apps.huts.models import Hut

        annotated = Hut.objects.annotate(v30=visit_window_annotation(Hut, days=30)).get(
            pk=hut.pk
        )
        assert annotated.v30 == 0  # Coalesce, not NULL


class TestChangelistSorting:
    """Sorting is asserted through Django's ChangeList (the machinery
    behind ?o=), independent of template rendering. Changelist rendering
    itself was broken under unfold 0.87 (pre-#269); it is smoke-tested
    separately in TestChangelistRendering below."""

    def _sorted_pks(
        self,
        admin_cls: type[HutsAdmin] | type[GeoPlaceAdmin],
        model: type[Model],
        column: str,
        user: User,
        descending: bool = True,
    ):
        from django.contrib import admin as django_admin
        from django.test import RequestFactory

        index = list(admin_cls.list_display).index(column) + 1
        request = RequestFactory().get(
            "/", {"o": f"-{index}" if descending else str(index)}
        )
        request.user = user
        ma = admin_cls(model, django_admin.site)
        cl = ma.get_changelist_instance(request)
        return list(cl.queryset.values_list("pk", flat=True))

    def test_hut_changelist_sorts_by_visits(
        self, superuser: User, seed_data: dict[str, int], hut: Hut
    ):
        from server.apps.huts.admin import HutsAdmin
        from server.apps.huts.models import Hut

        popular = hut
        quiet = (
            Hut.objects.filter(is_active=True, is_public=True)
            .exclude(pk=popular.pk)
            .first()
        )
        assert quiet is not None
        _count(popular, days_ago=0, n=25)
        _count(quiet, days_ago=0, n=1)

        pks = self._sorted_pks(HutsAdmin, Hut, "visits_30d", user=superuser)
        assert pks.index(popular.pk) < pks.index(quiet.pk)  # most visits first

    def test_geoplace_changelist_sorts_by_visits(
        self, superuser: User, seed_data: dict[str, int], place: GeoPlace
    ):
        from server.apps.geometries.admin import GeoPlaceAdmin
        from server.apps.geometries.models import GeoPlace

        popular = place
        quiet = (
            GeoPlace.objects.filter(is_active=True, is_public=True)
            .exclude(pk=popular.pk)
            .first()
        )
        assert quiet is not None
        _count(popular, days_ago=0, n=25)
        _count(quiet, days_ago=0, n=1)

        pks = self._sorted_pks(GeoPlaceAdmin, GeoPlace, "visits_30d", user=superuser)
        assert pks.index(popular.pk) < pks.index(quiet.pk)

    def test_columns_are_sortable(self):
        """Both columns expose admin_order_field (Django sorting contract)."""
        from server.apps.geometries.admin import GeoPlaceAdmin
        from server.apps.huts.admin import HutsAdmin

        for admin_cls in (HutsAdmin, GeoPlaceAdmin):
            for column in ("visits_30d", "visits_365d"):
                assert getattr(admin_cls, column).admin_order_field == column


class TestChangelistRendering:
    """Render smoke tests — possible since the unfold 0.108 upgrade (#269);
    under unfold 0.87 every changelist render raised TypeError."""

    @pytest.mark.parametrize(
        ("url_name", "admin_cls", "model"),
        [
            ("admin:huts_hut_changelist", "HutsAdmin", "Hut"),
            (
                "admin:geometries_geoplace_changelist",
                "GeoPlaceAdmin",
                "GeoPlace",
            ),
        ],
    )
    def test_changelist_renders_with_visit_columns(
        self,
        client: Client,
        superuser: User,
        seed_data: dict[str, int],
        url_name: str,
        admin_cls: str,
        model: str,
    ):
        if url_name.startswith("admin:huts"):
            from server.apps.huts import admin as admin_mod
        else:
            from server.apps.geometries import admin as admin_mod

        list_display = getattr(admin_mod, admin_cls).list_display
        client.force_login(superuser)
        response = client.get(reverse(url_name))
        assert response.status_code == 200
        content = response.content.decode()
        for column in ("visits_30d", "visits_365d"):
            index = list(list_display).index(column) + 1
            assert f"o={index}" in content  # sortable header link present
