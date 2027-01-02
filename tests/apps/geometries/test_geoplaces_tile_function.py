"""The restored clustered ``get_geoplaces_for_tiles`` function contract.

Migration ``0076_restore_clustered_geoplaces_tiles`` re-based the
function on the 0041 clustered shape (0068 had rebuilt it from 0028's
pre-clustering template). These tests pin the RESTORED contract:

* flat category properties (``category_slug``/``category_identifier``/
  ``category_order``/``color``/``parent_color``/``parent_slug``) — and
  NO flattened jsonb-object keys (ST_AsMVT flattens jsonb objects into
  top-level keys, which shadowed ``name``/``slug``/``color``);
* server-side clustering (``count``) at low zooms, raw features above
  the transition zone;
* ``category_tree`` subtree filtering (kind/group/domain ancestor
  match) — the OSM importer links leaf categories only, group-level
  overlay filters rely on this;
* comma-separated ``categories``/``categories_all`` values (the
  0028-era ``::text[]`` cast rejected plain ``a,b`` strings);
* the DB tile cache round trip.

Tiles are decoded with a compact in-test MVT parser (protobuf wire
format) — no decoder dependency exists in the project.
"""

from __future__ import annotations

import json
import math
import struct
from collections.abc import Iterator
from typing import Any

import pytest

from django.contrib.gis.geos import Point
from django.db import connection

from server.apps.categories.models import Category
from server.apps.geometries.models import GeoPlace

pytestmark = pytest.mark.django_db

#: Zurich-ish coordinates for tile math (dense enough to be realistic,
#: arbitrary enough to avoid colliding with seed data tiles).
LON, LAT = 8.55, 47.03


# ── minimal MVT decoder (protobuf wire format) ───────────────────────


def _varint(buf: bytes, pos: int) -> tuple[int, int]:
    result = shift = 0
    while True:
        byte = buf[pos]
        pos += 1
        result |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return result, pos
        shift += 7


def _fields(buf: bytes) -> Iterator[tuple[int, int, Any]]:
    """Yield ``(field, wire_type, value)`` protobuf triples.

    ``value`` is ``bytes`` for length-delimited fields (wire types 2/1/5)
    and ``int`` for varints — the union is inherent to the wire format,
    consumers branch on ``wire_type`` (hence ``Any`` in the signature).
    """
    pos = 0
    while pos < len(buf):
        key, pos = _varint(buf, pos)
        field, wtype = key >> 3, key & 7
        value: Any
        if wtype == 0:
            value, pos = _varint(buf, pos)
        elif wtype == 2:
            length, pos = _varint(buf, pos)
            value = buf[pos : pos + length]
            pos += length
        elif wtype == 5:
            value = buf[pos : pos + 4]
            pos += 4
        elif wtype == 1:
            value = buf[pos : pos + 8]
            pos += 8
        else:
            msg = f"unsupported wire type {wtype}"
            raise ValueError(msg)
        yield field, wtype, value


def decode_mvt(tile: bytes) -> list[dict[str, Any]]:
    """Feature property dicts of every layer in the tile."""
    features: list[dict[str, Any]] = []
    for field, wtype, value in _fields(tile):
        if field != 3 or wtype != 2:
            continue
        keys: list[str] = []
        values: list[Any] = []
        rows: list[list[int]] = []
        for lf, lwt, lval in _fields(value):
            if lf == 3 and lwt == 2:
                keys.append(lval.decode())
            elif lf == 4 and lwt == 2:
                for vf, vwt, vval in _fields(lval):
                    if vf == 1 and vwt == 2:
                        values.append(vval.decode("utf-8", "replace"))
                    elif vf == 2 and vwt == 5:
                        values.append(struct.unpack("<f", vval)[0])
                    elif vf == 3 and vwt == 1:
                        values.append(struct.unpack("<d", vval)[0])
                    elif vwt == 0:
                        values.append(bool(vval) if vf == 7 else vval)
            elif lf == 2 and lwt == 2:
                tags: list[int] = []
                for ff, fwt, fval in _fields(lval):
                    if ff == 2 and fwt == 2:
                        pos = 0
                        while pos < len(fval):
                            tag, pos = _varint(fval, pos)
                            tags.append(tag)
                rows.append(tags)
        for tags in rows:
            props = {
                keys[tags[i]]: values[tags[i + 1]] for i in range(0, len(tags) - 1, 2)
            }
            features.append(props)
    return features


# ── helpers ──────────────────────────────────────────────────────────


def _tile_xy(lon: float, lat: float, zoom: int) -> tuple[int, int]:
    n = 1 << zoom
    x = math.floor((lon + 180) / 360 * n)
    lat_rad = math.radians(lat)
    y = math.floor(
        (1 - math.log(math.tan(lat_rad) + 1 / math.cos(lat_rad)) / math.pi) / 2 * n
    )
    return x, y


def _fetch(zoom: int, params: dict[str, Any]) -> list[dict[str, Any]]:
    x, y = _tile_xy(LON, LAT, zoom)
    query = "SELECT get_geoplaces_for_tiles(%s, %s, %s, %s::jsonb)"
    with connection.cursor() as cursor:
        cursor.execute(query, [zoom, x, y, json.dumps(params)])
        tile = cursor.fetchone()[0]
    if not tile:
        return []
    return decode_mvt(bytes(tile))


def _category(slug: str, parent: Category | None = None, **kwargs: Any) -> Category:
    cat, _ = Category.objects.get_or_create(
        slug=slug,
        parent=parent,
        defaults={"name": slug, "color": kwargs.pop("color", "#111111"), **kwargs},
    )
    return cat


@pytest.fixture(autouse=True)
def _clean_tile_cache() -> None:
    """Tile-cache rows must never leak between tests (7-day TTL)."""
    with connection.cursor() as cursor:
        cursor.execute("TRUNCATE geometries_tile_cache")


@pytest.fixture
def poi_tree() -> dict[str, Category]:
    """A small place/category setup around the accommodation group.

    amenity (super-root, from migrations) → test groups → kinds; places
    link LEAF categories only (importer parity).
    """
    amenity = Category.objects.filter(slug="amenity", parent__slug="map").first()
    if amenity is None:
        amenity = _category("amenity")
    group = _category("accommodation", parent=amenity, color="#224E3B")
    hut = _category("hut", parent=group, color="#abcdef")
    hotel = _category("hotel", parent=group, color="#987654")
    viewpoint = _category("panorama-spot", parent=amenity, color="#4B8E43")

    def place(
        name: str,
        lat_offset: float,
        category: Category,
        importance: int,
        elevation: int | None = None,
    ) -> GeoPlace:
        place = GeoPlace.objects.create(
            name=name,
            location=Point(LON, LAT + lat_offset, srid=4326),
            country_code="CH",
            importance=importance,
            elevation=elevation,
            is_active=True,
            is_public=True,
        )
        place.categories.add(category)
        return place

    # three co-located huts (one cluster), a hotel and a viewpoint;
    # Clusterhutte B keeps elevation NULL (absent-property semantics)
    place("Clusterhutte A", 0.0000, hut, 30, elevation=2200)
    place("Clusterhutte B", 0.0001, hut, 20)
    place("Clusterhutte C", 0.0002, hut, 10, elevation=2100)
    place("Grand Hotel", 0.0001, hotel, 40, elevation=1800)
    place("Aussichtspunkt", 0.0000, viewpoint, 50, elevation=900)
    # viewpoint key maps to the seed-collision-safe slug panorama-spot
    return {"group": group, "hut": hut, "hotel": hotel, "viewpoint": viewpoint}


# ── tests ────────────────────────────────────────────────────────────


class TestRawPath:
    # setup-only fixture: requested via usefixtures, the parameter
    # stays only where the tree dict itself is referenced
    pytestmark = pytest.mark.usefixtures("poi_tree")

    def test_flat_category_props(self, poi_tree: dict[str, Category]) -> None:
        features = _fetch(14, {"lang": "de", "cache_ttl_days": 0})
        by_name = {f.get("name"): f for f in features}
        hut_feature = by_name["Clusterhutte A"]
        assert hut_feature["count"] == 1
        assert hut_feature["category_slug"] == "hut"
        assert hut_feature["category_identifier"] == "accommodation.hut"
        assert hut_feature["category_order"] == poi_tree["hut"].order
        assert hut_feature["color"] == poi_tree["hut"].color
        assert hut_feature["parent_slug"] == "accommodation"
        assert hut_feature["parent_color"] == poi_tree["group"].color
        assert hut_feature["slug"]

    def test_no_flattened_category_object_keys(self) -> None:
        """The 0041 ``category`` jsonb object flattened into top-level
        keys (order/identifier/name shadowing the real columns)."""
        features = _fetch(14, {"lang": "de", "cache_ttl_days": 0})
        all_keys: set[str] = set()
        for feature in features:
            all_keys.update(feature)
        assert "order" not in all_keys
        assert "identifier" not in all_keys

    def test_names_gated_by_max_label_zoom(self) -> None:
        features = _fetch(14, {"lang": "de", "max_label_zoom": 15, "cache_ttl_days": 0})
        assert features
        # below the label gate names are EMPTY STRINGS, not absent
        # (ST_AsMVT keeps '' as a present-but-empty property)
        assert all(not f.get("name") for f in features)


class TestClusterPath:
    pytestmark = pytest.mark.usefixtures("poi_tree")

    def test_clusters_carry_count(self) -> None:
        features = _fetch(5, {"lang": "de", "cache_ttl_days": 0})
        assert features
        huts = [f for f in features if f.get("category_slug") == "hut"]
        assert huts, "the three co-located huts must appear"
        assert max(f["count"] for f in huts) == 3
        # cluster zone carries no identity (empty strings, not NULL —
        # ST_AsMVT keeps empty strings as present-but-empty props)
        assert all(not f.get("name") for f in features)
        assert all(not f.get("slug") for f in features)

    def test_high_zoom_returns_raw_features(self) -> None:
        features = _fetch(14, {"lang": "de", "cache_ttl_days": 0})
        assert features
        assert all(f["count"] == 1 for f in features)


class TestElevationField:
    """``elevation`` is opt-in via ``fields`` (migration 0077)."""

    pytestmark = pytest.mark.usefixtures("poi_tree")

    ELEVATION_FIELDS = "color,importance,count,name,slug,elevation"

    def test_raw_features_carry_elevation_when_requested(self) -> None:
        features = _fetch(
            14, {"lang": "de", "fields": self.ELEVATION_FIELDS, "cache_ttl_days": 0}
        )
        by_name = {f.get("name"): f for f in features}
        assert by_name["Clusterhutte A"]["elevation"] == 2200
        assert by_name["Aussichtspunkt"]["elevation"] == 900
        # NULL elevation (Clusterhutte B) is OMITTED, not zero
        assert "elevation" not in by_name["Clusterhutte B"]

    def test_elevation_absent_when_not_requested(self) -> None:
        """Non-opting consumers' tiles stay byte-identical."""
        features = _fetch(14, {"lang": "de", "cache_ttl_days": 0})
        assert features
        assert all("elevation" not in f for f in features)

    def test_cluster_features_never_carry_elevation(self) -> None:
        features = _fetch(
            5, {"lang": "de", "fields": self.ELEVATION_FIELDS, "cache_ttl_days": 0}
        )
        assert features
        # cluster zone: every feature is a cluster feature (count > 1
        # or a singleton cell) — none carries elevation
        assert all("elevation" not in f for f in features)

    def test_transition_individuals_carry_elevation(self) -> None:
        """The clustered path's raw twin (graduated individuals) opts
        into elevation like the full raw path does."""
        features = _fetch(
            8,
            {
                "lang": "de",
                "fields": self.ELEVATION_FIELDS,
                "cluster_max_zoom": 7,
                "cache_ttl_days": 0,
            },
        )
        viewpoint = [f for f in features if f.get("category_slug") == "panorama-spot"]
        assert len(viewpoint) == 1
        assert viewpoint[0]["count"] == 1
        assert viewpoint[0]["elevation"] == 900


class TestTransitionIdentity:
    """Graduated individuals in the transition zone carry real
    identity (migration 0077 fixed the ''-slug/name twin)."""

    pytestmark = pytest.mark.usefixtures("poi_tree")

    def test_transition_individuals_carry_slug(self) -> None:
        # cluster_max_zoom=7 → z8/z9 transition; the viewpoint
        # (importance 50 >= default threshold) graduates raw at z8
        features = _fetch(8, {"lang": "de", "cluster_max_zoom": 7, "cache_ttl_days": 0})
        viewpoint = [f for f in features if f.get("category_slug") == "panorama-spot"]
        assert len(viewpoint) == 1
        assert viewpoint[0]["slug"], "graduated individuals need a real slug"
        # below the default max_label_zoom (14) names stay gated
        assert not viewpoint[0]["name"]

    def test_transition_names_at_label_zoom(self) -> None:
        features = _fetch(
            8,
            {
                "lang": "de",
                "cluster_max_zoom": 7,
                "max_label_zoom": 8,
                "cache_ttl_days": 0,
            },
        )
        viewpoint = [f for f in features if f.get("category_slug") == "panorama-spot"]
        assert viewpoint[0]["name"] == "Aussichtspunkt"
        assert viewpoint[0]["slug"]

    def test_full_clustering_zone_stays_anonymous(self) -> None:
        """Cluster features (including singleton cells) keep ''
        identity — members resolve via the nearby endpoint on click."""
        features = _fetch(8, {"lang": "de", "cluster_max_zoom": 7, "cache_ttl_days": 0})
        # the hotel (importance 40 < 50) still clusters at z8 — even
        # as a singleton cell it carries no identity
        hotel = [f for f in features if f.get("category_slug") == "hotel"]
        assert len(hotel) == 1
        assert hotel[0]["count"] == 1
        assert not hotel[0]["slug"]
        assert not hotel[0]["name"]


class TestCategoryFilters:
    pytestmark = pytest.mark.usefixtures("poi_tree")

    def test_category_tree_matches_group(self) -> None:
        features = _fetch(
            14, {"lang": "de", "category_tree": "accommodation", "cache_ttl_days": 0}
        )
        assert {f["category_slug"] for f in features} == {"hut", "hotel"}

    def test_category_tree_matches_domain(self) -> None:
        features = _fetch(
            14, {"lang": "de", "category_tree": "amenity", "cache_ttl_days": 0}
        )
        assert {f["category_slug"] for f in features} == {
            "hut",
            "hotel",
            "panorama-spot",
        }

    def test_category_tree_unknown_slug_is_empty(self) -> None:
        features = _fetch(
            14, {"lang": "de", "category_tree": "does_not_exist", "cache_ttl_days": 0}
        )
        assert features == []

    def test_comma_separated_categories_or(self) -> None:
        """Plain ``a,b`` values must parse (the 0028-era ``::text[]``
        cast rejected them)."""
        features = _fetch(
            14,
            {"lang": "de", "categories": "hut,hotel", "cache_ttl_days": 0},
        )
        assert {f["category_slug"] for f in features} == {"hut", "hotel"}

    def test_categories_all_requires_every_slug(self) -> None:
        features = _fetch(
            14,
            {"lang": "de", "categories_all": "hut,hotel", "cache_ttl_days": 0},
        )
        # no single place links both hut and hotel
        assert features == []


class TestTileCache:
    pytestmark = pytest.mark.usefixtures("poi_tree")

    def test_tile_cached_and_served(self) -> None:
        first = _fetch(5, {"lang": "de", "cache_ttl_days": 1})
        with connection.cursor() as cursor:
            cursor.execute("SELECT count(*) FROM geometries_tile_cache")
            assert cursor.fetchone()[0] >= 1
        second = _fetch(5, {"lang": "de", "cache_ttl_days": 1})
        assert len(first) == len(second)

    def test_zero_ttl_never_persists(self) -> None:
        _fetch(5, {"lang": "de", "cache_ttl_days": 0})
        with connection.cursor() as cursor:
            cursor.execute("SELECT count(*) FROM geometries_tile_cache")
            assert cursor.fetchone()[0] == 0


class TestPrimaryCategoryIsTheAnchor:
    """geometries.0078: a place's primary category is its ANCHOR (the
    stored ``kind``), then tree order.

    A seasonal place carries one association per operating mode — a hut
    is ``hut`` classified ``mode.standard`` and ``selfhut`` classified
    ``mode.reduced`` — and ``kinds.py`` already resolves the kind to the
    ``standard`` one. Both SQL functions used to rank by bare tree
    order, where ``selfhut`` (40) sorts before ``hut`` (50): every
    staffed hut rendered with the UNATTENDED icon (owner report,
    Wildstrubelh\"utte SAC).

    This is a DIFFERENTIAL test: it runs the live (fixed) functions,
    then the pre-0078 bodies side by side in the SAME test. The middle
    step is the bug reproduced on the old code — on every run, which is
    the only proof of a regression test that holds (rolling the database
    back outside pytest cannot show it: ``--reuse-db`` re-applies the
    migration at session start).

    Safety: ``CREATE OR REPLACE FUNCTION`` is transactional in Postgres.
    The old bodies are installed inside a SAVEPOINT of the test's own
    transaction and rolled back — nothing is committed, so nothing can
    leak into the reused database. (NOT ``transaction=True`` + a restore
    ``finally``: that commits the DDL, and a run killed between install
    and restore would leave the OLD body in place — ``serialized_rollback``
    restores rows only, and ``--reuse-db`` does not heal a body swapped
    while the migration is still recorded as applied.)
    """

    pytestmark = pytest.mark.usefixtures("poi_tree")

    @staticmethod
    def _seasonal_hut(poi_tree: dict[str, Category], kind_slug: str) -> GeoPlace:
        """A place with TWO associations — ``hut`` (mode.standard, the
        open season) and ``selfhut`` (mode.reduced, the closed season)
        — anchored on ``kind_slug``. Self-contained: the classifier tree
        and ``selfhut`` are seed data, which the per-test flush and
        ``--reuse-db`` do not guarantee."""
        from server.apps.geometries.models import GeoPlaceCategory

        mode = _category("mode")
        standard = _category("standard", parent=mode, identifier="mode.standard")
        reduced = _category("reduced", parent=mode, identifier="mode.reduced")
        group = poi_tree["group"]
        selfhut = _category("selfhut", parent=group, color="#654321")
        hut = poi_tree["hut"]
        # The bug needs the CLOSED-season type to sort FIRST in tree order
        # (production: selfhut 40 < hut 50 — the seed carries these values;
        # pinning them keeps the precondition true where the tree is seeded
        # differently). The other way round the old ranking would already
        # pick ``hut`` and the middle step below would prove nothing.
        Category.objects.filter(pk=selfhut.pk).update(order=40)
        Category.objects.filter(pk=hut.pk).update(order=50)
        selfhut.refresh_from_db()
        hut.refresh_from_db()
        assert selfhut.order < hut.order, (selfhut.order, hut.order)

        place = GeoPlace.objects.create(
            name="Staffed Hut",
            location=Point(LON, LAT, srid=4326),
            country_code="CH",
            importance=80,
            is_active=True,
            is_public=True,
        )
        GeoPlaceCategory.objects.create(
            geo_place=place, category=hut, classifier=standard
        )
        GeoPlaceCategory.objects.create(
            geo_place=place, category=selfhut, classifier=reduced
        )
        kind = hut if kind_slug == "hut" else selfhut
        GeoPlace.objects.filter(pk=place.pk).update(kind=kind)
        place.refresh_from_db()
        return place

    @staticmethod
    def _resolved(slug: str) -> tuple[str, str]:
        """(tile icon category, membership category) for one place —
        through BOTH functions. ``cache_ttl_days: 0`` on the tile call,
        or the second read would return the first one's cached tile and
        hide a body swap."""
        feature = next(
            f
            for f in _fetch(14, {"lang": "de", "cache_ttl_days": 0})
            if f.get("slug") == slug
        )
        envelope = Point(LON, LAT, srid=4326).buffer(0.02)
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT category_slug FROM geoplaces_cluster_membership"
                "(%s, %s, %s::jsonb) WHERE slug = %s",
                [
                    14,
                    envelope.wkt,
                    json.dumps({"category_tree": "accommodation"}),
                    slug,
                ],
            )
            row = cursor.fetchone()
        assert row is not None, "the hut must be a member of its cell"
        return str(feature["category_slug"]), str(row[0])

    @pytest.mark.parametrize("kind_slug", ["hut", "selfhut"])
    def test_anchor_fixes_what_tree_order_broke(
        self, poi_tree: dict[str, Category], kind_slug: str
    ) -> None:
        import importlib

        from django.db import transaction

        migration = importlib.import_module(
            "server.apps.geometries.migrations.0078_primary_category_is_the_anchor"
        )
        place = self._seasonal_hut(poi_tree, kind_slug)
        # the category follows the STORED anchor — a "fix" that hardcoded
        # mode.standard instead would fail the selfhut case
        assert self._resolved(place.slug) == (kind_slug, kind_slug)

        savepoint = transaction.savepoint_create()
        with connection.cursor() as cursor:
            # both: the tile function's clustered path calls membership
            cursor.execute(migration.PRE_0078_MEMBERSHIP_SQL)
            cursor.execute(migration.PRE_0078_FUNCTION_SQL)
        try:
            # the OLD ranking, on the OLD bodies — the bug, reproduced
            # on every run (a fixture that stops triggering it fails here)
            assert self._resolved(place.slug) == ("selfhut", "selfhut")
        finally:
            # reporting hygiene only — the test's own transaction is
            # what keeps the database safe
            transaction.savepoint_rollback(savepoint)

        # the savepoint rollback restored the live (fixed) bodies
        assert self._resolved(place.slug) == (kind_slug, kind_slug)

    def test_place_without_classifier_keeps_tree_order(self) -> None:
        """No seasonal associations → the anchor already IS the first
        category by order; the ranking change is a no-op."""
        features = _fetch(14, {"lang": "de", "cache_ttl_days": 0})
        by_name = {f.get("name"): f for f in features}
        assert by_name["Clusterhutte A"]["category_slug"] == "hut"
        assert by_name["Grand Hotel"]["category_slug"] == "hotel"


class Test0078ReversePurges:
    """Rolling back 0078 restores the OLD ranking, so the rows the new
    ranking wrote into the tile cache are stale in the other direction:
    the reverse must purge too. Both purges used to be no-ops in reverse
    while the comments claimed the leading one "runs FIRST" backwards —
    Django replays the reversed operation list back to front."""

    def test_reverse_of_the_leading_purge_purges(self) -> None:
        import importlib

        from django.db import migrations

        migration = importlib.import_module(
            "server.apps.geometries.migrations.0078_primary_category_is_the_anchor"
        )

        operations = migration.Migration.operations
        # backwards this operation runs LAST (after the old bodies are
        # back) — its reverse must purge
        assert operations[0].reverse_sql == migration.CACHE_PURGE_SQL
        # the trailing purge only has to run forwards
        assert operations[-1].sql == migration.CACHE_PURGE_SQL
        assert operations[-1].reverse_sql == migrations.RunSQL.noop


# ── geometries.0079: the isolation stage (openspec poi-density-rank) ──
#
# ``isolation_m`` — the distance to the 20th nearest same-family drawable
# place inside the 3 km cap — is opt-in (``fields`` names it AND an integer
# ``isolation_floor`` rides the request), computed per tile build from the
# tile's halo and never on cluster features. The scene below places places
# at TRUE-METRE offsets through the inverse Web-Mercator projection, so the
# SQL's planar metric (Mercator x cos(latitude of the feature)) and the
# Python port (``geometries.config.density``) see the same metres.

R_MERCATOR = 6378137.0


def _tile_centre(zoom: int, x: int, y: int) -> tuple[float, float]:
    """WGS84 centre of a slippy-map tile."""
    n = 1 << zoom
    lon = (x + 0.5) * 360 / n - 180
    lat = math.degrees(
        2 * math.atan(math.exp(math.pi * (1 - 2 * (y + 0.5) / n))) - math.pi / 2
    )
    return lon, lat


# ~38 km east of the poi_tree places: no halo overlap; the CENTRE of its
# z14 tile, so every place of the city ring stays inside that tile
_SCENE_XY = _tile_xy(LON + 0.5, LAT, 14)
SCENE_LON, SCENE_LAT = _tile_centre(14, *_SCENE_XY)


def _offset(lon: float, lat: float, dx_m: float, dy_m: float) -> Point:
    """A WGS84 point ``dx_m``/``dy_m`` TRUE metres east/north of
    ``(lon, lat)`` (the inverse of the stage's planar metric)."""
    coslat = math.cos(math.radians(lat))
    x = R_MERCATOR * math.radians(lon) + dx_m / coslat
    y = (
        R_MERCATOR * math.log(math.tan(math.pi / 4 + math.radians(lat) / 2))
        + dy_m / coslat
    )
    lon2 = math.degrees(x / R_MERCATOR)
    lat2 = math.degrees(2 * math.atan(math.exp(y / R_MERCATOR)) - math.pi / 2)
    return Point(lon2, lat2, srid=4326)


def _tile_bytes(zoom: int, x: int, y: int, params: dict[str, Any]) -> bytes:
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT get_geoplaces_for_tiles(%s, %s, %s, %s::jsonb)",
            [zoom, x, y, json.dumps(params)],
        )
        tile = cursor.fetchone()[0]
    return bytes(tile) if tile else b""


def _fetch_tile(
    zoom: int, x: int, y: int, params: dict[str, Any]
) -> list[dict[str, Any]]:
    return decode_mvt(_tile_bytes(zoom, x, y, params))


#: ``fields`` of every isolation request below (the elevation precedent).
ISO_FIELDS = "color,importance,count,name,slug,elevation,isolation_m"


@pytest.fixture
def isolation_scene() -> dict[str, Any]:
    """Two families and four scenes around ``SCENE_LON/LAT``:

    * the CITY: ``City Restaurant`` at the centre with 25 restaurants at
      48 … 240 m (golden-angle spread, distinct radii) and 3 low-importance
      (48) restaurants — the transition zone graduates the 60s raw and
      leaves the 48s clustered;
    * the MULTI-FAMILY place 8 km east: restaurant AND museum, 20
      restaurants at 100 m around it, 5 museums at 200 m;
    * the MUSEUM 8 km north with 30 information boards (importance 20) at
      150 m — below tourism's floor;
    * the CORNER place exactly on a z14 tile corner with 19 colleagues
      1 km inside the tile and one at 2,999 m beyond the corner.
    """
    amenity = Category.objects.filter(slug="amenity", parent__slug="map").first()
    if amenity is None:
        amenity = _category("amenity")
    restaurant_group = _category("density_restaurant", parent=amenity, color="#B5533C")
    restaurant_kind = _category("density_restaurant_kind", parent=restaurant_group)
    tourism_group = _category("density_tourism", parent=amenity, color="#3C6CB5")
    museum_kind = _category("density_museum", parent=tourism_group)
    board_kind = _category("density_board", parent=tourism_group)

    def place(
        name: str,
        at: Point,
        categories: list[Category],
        importance: int,
    ) -> GeoPlace:
        obj = GeoPlace.objects.create(
            name=name,
            location=at,
            country_code="CH",
            importance=importance,
            is_active=True,
            is_public=True,
        )
        for category in categories:
            obj.categories.add(category)
        return obj

    centre = Point(SCENE_LON, SCENE_LAT, srid=4326)
    city = place("City Restaurant", centre, [restaurant_kind], 60)
    ring: list[GeoPlace] = []
    for i in range(1, 26):
        radius = 40 + 8 * i
        angle = math.radians(i * 137.5)
        ring.append(
            place(
                f"Ring {i:02d}",
                _offset(
                    SCENE_LON,
                    SCENE_LAT,
                    radius * math.cos(angle),
                    radius * math.sin(angle),
                ),
                [restaurant_kind],
                # distinct importances (>= 50: every ring place graduates
                # raw in the transition zone) give the tile a deterministic
                # feature order — 0078's ``ORDER BY importance DESC`` alone
                # leaves ties to the plan
                60 + i,
            )
        )
    low = [
        place(
            f"Low {i}",
            _offset(SCENE_LON, SCENE_LAT, 150 + 30 * i, 90),
            [restaurant_kind],
            48,
        )
        for i in range(3)
    ]
    multi_lon = SCENE_LON + 0.12
    multi = place(
        "Multi Place",
        Point(multi_lon, SCENE_LAT, srid=4326),
        [restaurant_kind, museum_kind],
        60,
    )
    for i in range(20):
        place(
            f"Multi Restaurant {i:02d}",
            _offset(multi_lon, SCENE_LAT, 100, 100 + 5 * i),
            [restaurant_kind],
            60,
        )
    for i in range(5):
        place(
            f"Multi Museum {i}",
            _offset(multi_lon, SCENE_LAT, -200, 60 * i),
            [museum_kind],
            60,
        )

    museum_lat = SCENE_LAT + 0.12
    museum = place(
        "Lonely Museum", Point(SCENE_LON, museum_lat, srid=4326), [museum_kind], 80
    )
    for i in range(30):
        place(
            f"Board {i:02d}",
            _offset(SCENE_LON, museum_lat, 150 * math.cos(i), 150 * math.sin(i)),
            [board_kind],
            20,
        )

    # the corner: the SE corner of the z14 tile three tiles east and south
    # of the scene centre's (its own halo never reaches the city)
    x, y = _SCENE_XY[0] + 3, _SCENE_XY[1] + 3
    n = 1 << 14
    corner_lon = (x + 1) * 360 / n - 180
    corner_lat = math.degrees(
        2 * math.atan(math.exp(math.pi * (1 - 2 * (y + 1) / n))) - math.pi / 2
    )
    corner = place(
        "Corner Place", Point(corner_lon, corner_lat, srid=4326), [restaurant_kind], 60
    )
    for i in range(19):
        place(
            f"Inside {i:02d}",
            _offset(corner_lon, corner_lat, -1000 + 20 * i, -1000 + 20 * i),
            [restaurant_kind],
            60,
        )
    place(
        "Beyond The Corner",
        _offset(corner_lon, corner_lat, 2999 / math.sqrt(2), 2999 / math.sqrt(2)),
        [restaurant_kind],
        60,
    )
    return {
        "restaurant_group": restaurant_group,
        "restaurant_kind": restaurant_kind,
        "tourism_group": tourism_group,
        "museum_kind": museum_kind,
        "board_kind": board_kind,
        "city": city,
        "ring": ring,
        "low": low,
        "multi": multi,
        "museum": museum,
        "corner": corner,
        "corner_xy": (x, y),
    }


def _iso_params(floor: int | str | None = 48, **extra: Any) -> dict[str, Any]:
    params: dict[str, Any] = {
        "lang": "de",
        "fields": ISO_FIELDS,
        "cache_ttl_days": 0,
        **extra,
    }
    if floor is not None:
        params["isolation_floor"] = floor
    return params


def _by_slug(features: list[dict[str, Any]]) -> dict[Any, dict[str, Any]]:
    return {f.get("slug"): f for f in features}


class TestIsolationStage:
    """geometries.0079 — the opt-in ``isolation_m`` property."""

    CITY = (SCENE_LON, SCENE_LAT)

    def _city_tile(
        self, floor: int | str | None = 48, **extra: Any
    ) -> list[dict[str, Any]]:
        x, y = _tile_xy(*self.CITY, 14)
        return _fetch_tile(
            14, x, y, _iso_params(floor, category_tree="density_restaurant", **extra)
        )

    def test_opt_in_on_the_raw_path(self, isolation_scene: dict[str, Any]) -> None:
        features = self._city_tile()
        by_slug = _by_slug(features)
        expected_slugs = {
            p.slug
            for p in (
                isolation_scene["city"],
                *isolation_scene["ring"],
                *isolation_scene["low"],
            )
        }
        assert {f["slug"] for f in features} == expected_slugs, expected_slugs - {
            f["slug"] for f in features
        }
        assert len(features) == 29
        # the 20th nearest of the centre: ring i=1..16 (48 … 168 m), the first
        # low place (175 m), ring i=17..19 (176, 184, 192 m) — the 20th is 192
        assert by_slug[isolation_scene["city"].slug]["isolation_m"] == 192
        # every raw feature carries the property (never NULL)
        assert all("isolation_m" in f for f in features)
        assert all(isinstance(f["isolation_m"], int) for f in features)
        # the same tile without the field carries none
        plain = _fetch_tile(
            14,
            *_tile_xy(*self.CITY, 14),
            {"lang": "de", "cache_ttl_days": 0, "category_tree": "density_restaurant"},
        )
        assert len(plain) == len(features)
        assert all("isolation_m" not in f for f in plain)

    @pytest.mark.usefixtures("isolation_scene")
    def test_absent_without_the_token_and_byte_identical(self) -> None:
        """Without the field in ``fields``, or with a missing / invalid
        floor, the stage does not run and the tile equals one whose
        ``fields`` lists everything but ``isolation_m``."""
        x, y = _tile_xy(*self.CITY, 14)
        everything_else = "color,importance,count,name,slug,elevation"
        reference = _tile_bytes(
            14,
            x,
            y,
            {
                "lang": "de",
                "fields": everything_else,
                "cache_ttl_days": 0,
                "category_tree": "density_restaurant",
            },
        )
        assert b"isolation_m" not in reference
        for params in (
            # the field named, the floor missing …
            {
                "lang": "de",
                "fields": ISO_FIELDS,
                "cache_ttl_days": 0,
                "category_tree": "density_restaurant",
            },
            # … or not an integer 0-100
            {
                "lang": "de",
                "fields": ISO_FIELDS,
                "isolation_floor": "abc",
                "cache_ttl_days": 0,
                "category_tree": "density_restaurant",
            },
            {
                "lang": "de",
                "fields": ISO_FIELDS,
                "isolation_floor": "101",
                "cache_ttl_days": 0,
                "category_tree": "density_restaurant",
            },
            {
                "lang": "de",
                "fields": ISO_FIELDS,
                "isolation_floor": "-1",
                "cache_ttl_days": 0,
                "category_tree": "density_restaurant",
            },
            {
                "lang": "de",
                "fields": ISO_FIELDS,
                "isolation_floor": "4.5",
                "cache_ttl_days": 0,
                "category_tree": "density_restaurant",
            },
            {
                "lang": "de",
                "fields": ISO_FIELDS,
                "isolation_floor": "",
                "cache_ttl_days": 0,
                "category_tree": "density_restaurant",
            },
            # the floor without the field
            {
                "lang": "de",
                "fields": everything_else,
                "isolation_floor": 48,
                "cache_ttl_days": 0,
                "category_tree": "density_restaurant",
            },
        ):
            assert _tile_bytes(14, x, y, params) == reference, params

    def test_the_floor_decides_who_counts(
        self, isolation_scene: dict[str, Any]
    ) -> None:
        """Boards below tourism's floor do not crowd a museum; with a low
        floor they do."""
        x, y = _tile_xy(SCENE_LON, SCENE_LAT + 0.12, 14)
        params = _iso_params(50, category_tree="density_tourism")
        museum = _by_slug(_fetch_tile(14, x, y, params))[isolation_scene["museum"].slug]
        assert museum["isolation_m"] == 3000  # the 30 boards are below 50: isolated
        params = _iso_params(10, category_tree="density_tourism")
        crowded = _by_slug(_fetch_tile(14, x, y, params))[
            isolation_scene["museum"].slug
        ]
        assert crowded["isolation_m"] < 3000  # the boards count now
        assert crowded["isolation_m"] == 150

    def test_a_multi_family_place_is_measured_per_family(
        self, isolation_scene: dict[str, Any]
    ) -> None:
        x, y = _tile_xy(SCENE_LON + 0.12, SCENE_LAT, 14)
        restaurant = _by_slug(
            _fetch_tile(14, x, y, _iso_params(48, category_tree="density_restaurant"))
        )[isolation_scene["multi"].slug]
        tourism = _by_slug(
            _fetch_tile(14, x, y, _iso_params(50, category_tree="density_tourism"))
        )[isolation_scene["multi"].slug]
        # among its 20 restaurants (141 … 219 m): the 20th = the farthest
        assert restaurant["isolation_m"] == round(math.sqrt(100**2 + 195**2))
        assert tourism["isolation_m"] == 3000  # only 5 museums: fewer than twenty

    def test_tile_invariance_at_a_tile_corner(
        self, isolation_scene: dict[str, Any]
    ) -> None:
        """A place exactly on a z14 tile corner, its 20th colleague at
        2,999 m BEYOND the corner: every tile that draws it finds that
        colleague through the halo and reports the same value."""
        scene = isolation_scene
        x, y = scene["corner_xy"]
        values: dict[tuple[int, int], Any] = {}
        slug = scene["corner"].slug
        for tx in range(x - 1, x + 2):
            for ty in range(y - 1, y + 2):
                features = _fetch_tile(
                    14, tx, ty, _iso_params(48, category_tree="density_restaurant")
                )
                corner = _by_slug(features).get(slug)
                if corner is not None:
                    values[(tx, ty)] = corner["isolation_m"]
        assert len(values) >= 2, values  # the corner place is on the boundary
        assert set(values.values()) == {2999}, values

    def test_the_transition_twin_carries_it_and_clusters_do_not(
        self, isolation_scene: dict[str, Any]
    ) -> None:
        x, y = _tile_xy(*self.CITY, 14)
        features = _fetch_tile(
            14,
            x,
            y,
            _iso_params(48, category_tree="density_restaurant", cluster_max_zoom=13),
        )
        twins = [f for f in features if f.get("slug")]
        clusters = [f for f in features if not f.get("slug")]
        # the 26 places of importance 60 graduate raw in the transition
        # zone; the three of importance 48 stay clustered (singleton cells)
        assert len(twins) == 26, [f.get("slug") for f in twins]
        # the three of importance 48 stay clustered (cells of ~50-78 m may
        # hold two of them)
        assert clusters and sum(f["count"] for f in clusters) == 3
        city = _by_slug(twins)[isolation_scene["city"].slug]
        assert city["isolation_m"] == 192
        assert all("isolation_m" in f for f in twins)
        assert all("isolation_m" not in f for f in clusters)

    @pytest.mark.usefixtures("isolation_scene")
    def test_the_field_and_the_floor_are_cache_namespaces(self) -> None:
        x, y = _tile_xy(*self.CITY, 14)
        without = _fetch_tile(
            14,
            x,
            y,
            {"lang": "de", "category_tree": "density_restaurant", "cache_ttl_days": 1},
        )
        with_field = self._city_tile(48, cache_ttl_days=1)
        other_floor = self._city_tile(50, cache_ttl_days=1)
        with connection.cursor() as cursor:
            cursor.execute("SELECT count(*) FROM geometries_tile_cache")
            assert cursor.fetchone()[0] == 3
        assert all("isolation_m" not in f for f in without)
        assert all("isolation_m" in f for f in with_field)
        assert all("isolation_m" in f for f in other_floor)
        # a cached tile is served as requested (no recomputation)
        assert (
            _fetch_tile(
                14,
                x,
                y,
                {
                    "lang": "de",
                    "category_tree": "density_restaurant",
                    "cache_ttl_days": 1,
                },
            )
            == without
        )

    def test_parity_with_the_python_port(self, isolation_scene: dict[str, Any]) -> None:
        """The stage's integers equal ``geometries.config.density``'s port
        (same k, cap, floor and metric) on the city tile."""
        import numpy as np

        from server.apps.geometries.config.density import isolation_values, web_mercator

        features = self._city_tile()
        by_slug = _by_slug(features)
        places = [
            isolation_scene["city"],
            *isolation_scene["ring"],
            *isolation_scene["low"],
        ]
        ids = np.array([p.id for p in places], dtype=np.int64)
        coords = np.array([web_mercator(p.location.x, p.location.y) for p in places])
        cos = np.array([math.cos(math.radians(p.location.y)) for p in places])
        expected = isolation_values(
            coords[:, 0], coords[:, 1], cos, coords[:, 0], coords[:, 1], ids, ids
        )
        slug_by_id = {p.slug: value for p, value in zip(places, expected, strict=True)}
        for slug, value in slug_by_id.items():
            assert by_slug[slug]["isolation_m"] == int(value), slug

    @pytest.mark.usefixtures("isolation_scene")
    def test_the_halo_scan_uses_the_location_index(self) -> None:
        """The halo's bbox predicate is SARGABLE and served by the place
        table's spatial index: the halo query of the migration (its text)
        filters ``gp.location && halo_bbox`` — a bare geometry operator on
        the indexed column, no function around it, no ``OR`` — before the
        category filters, and the planner of a tiny test table (which
        prefers the category index for everything) uses the GiST index on
        ``location`` for that predicate as soon as sequence scans are off.
        On real data the halo plan is a bitmap index scan on
        ``geometries_geoplace_location_*`` (the benchmark's EXPLAIN pins
        it there)."""
        import importlib
        import re

        migration = importlib.import_module(
            "server.apps.geometries.migrations.0079_tile_isolation_stage"
        )
        halos = re.findall(
            r"halo AS MATERIALIZED \(\n(.*?)\n    \),\n\n    halo_pts",
            migration.FUNCTION_SQL,
            re.DOTALL,
        )
        assert len(halos) == 2  # the clustered and the raw isolation variant
        for halo_select in halos:
            where = halo_select[halo_select.index("WHERE") :]
            assert "AND gp.location && halo_bbox\n" in where
            assert where.index("gp.location && halo_bbox") < where.index(
                "categories_array"
            )
            assert "OR gp.location" not in where  # never inside an OR
        x, y = _tile_xy(*self.CITY, 14)
        with connection.cursor() as cursor:
            cursor.execute("SET LOCAL enable_seqscan = off")
            # the operator alone: the GiST index on ``location`` is its only
            # index-served plan (the visibility flags have their own partial
            # indexes, which a five-row table prefers for everything)
            cursor.execute(
                "EXPLAIN (FORMAT JSON) SELECT gp.id FROM geometries_geoplace gp "
                "WHERE gp.location && ST_Transform(ST_TileEnvelope(%s, %s, %s), 4326)",
                [14, x, y],
            )
            plan = cursor.fetchone()[0][0]["Plan"]
        nodes: list[dict[str, Any]] = []

        def walk(node: dict[str, Any]) -> None:
            nodes.append(node)
            for child in node.get("Plans", []):
                walk(child)

        walk(plan)
        index_nodes = [
            n
            for n in nodes
            if n["Node Type"] in ("Index Scan", "Bitmap Index Scan", "Index Only Scan")
        ]
        assert index_nodes, plan
        assert any("location" in str(n.get("Index Cond", "")) for n in index_nodes), [
            n.get("Index Name") for n in index_nodes
        ]

    def test_the_pair_budget_guard_fails_open(
        self, isolation_scene: dict[str, Any]
    ) -> None:
        """Over the budget the tile is built and cached WITHOUT the property
        and a WARNING names the tile; under it the property is there. The
        function is swapped for a copy with the budget at 100 pairs inside
        a savepoint (the body's literal is 1,000,000 — a fixture past it
        would need a million rows); the swap is rolled back with the test."""
        import importlib

        from django.db import transaction

        migration = importlib.import_module(
            "server.apps.geometries.migrations.0079_tile_isolation_stage"
        )
        from server.apps.geometries.config import density

        body = migration.FUNCTION_SQL
        budget = str(density.PAIR_BUDGET)
        # fcells of BOTH paths (the only place the budget gates the stage:
        # an empty fcells leaves the map empty), and the warning
        assert body.count(f"<= {budget}") == 2 and body.count(f"> {budget}") == 1
        small = body.replace(f"<= {budget}", "<= 100").replace(f"> {budget}", "> 100")
        x, y = _tile_xy(*self.CITY, 14)
        warnings_seen: list[str] = []

        def _on_notice(diag: Any) -> None:
            # psycopg 3 delivers server messages through notice handlers
            if str(getattr(diag, "severity", "")).upper() == "WARNING":
                warnings_seen.append(str(getattr(diag, "message_primary", diag)))

        connection.connection.add_notice_handler(_on_notice)
        savepoint = transaction.savepoint_create()
        try:
            with connection.cursor() as cursor:
                cursor.execute(small)
            with connection.cursor() as cursor:
                cursor.execute("TRUNCATE geometries_tile_cache")
            # 29 features x 29 halo rows = 841 pairs > 100: skipped
            over = _fetch_tile(
                14,
                x,
                y,
                _iso_params(48, category_tree="density_restaurant", cache_ttl_days=1),
            )
            assert len(over) == 29
            assert all("isolation_m" not in f for f in over)
            with connection.cursor() as cursor:
                cursor.execute("SELECT count(*) FROM geometries_tile_cache")
                assert cursor.fetchone()[0] == 1  # cached as served
            notices = [n for n in warnings_seen if "isolation stage skipped" in n]
            assert notices, warnings_seen
            assert (
                f"tile 14/{x}/{y}: 29 features x 29 halo rows" in notices[0]
                and "budget" in notices[0]
            )
            # 1 feature x 29 halo rows = 29 pairs <= 100: the stage runs
            warnings_seen.clear()
            under = _fetch_tile(
                14,
                x,
                y,
                _iso_params(
                    48,
                    category_tree="density_restaurant",
                    cache_ttl_days=1,
                    max_features=1,
                ),
            )
            assert len(under) == 1
            under_slug, under_value = under[0]["slug"], under[0]["isolation_m"]
        finally:
            transaction.savepoint_rollback(savepoint)
            connection.connection.remove_notice_handler(_on_notice)
        # the live body is back: the full tile carries the property, and the
        # stage's value for the limited tile is the place's own
        full = {f["slug"]: f["isolation_m"] for f in self._city_tile()}
        assert len(full) == 29 and under_value != 3000
        assert full[under_slug] == under_value

    def test_the_migration_body_mirrors_the_config(self) -> None:
        """The function body's constants are the ones the Python port, the
        benchmarks and the tests read (``geometries.config.density``)."""
        import importlib

        from server.apps.geometries.config import density

        migration = importlib.import_module(
            "server.apps.geometries.migrations.0079_tile_isolation_stage"
        )
        body = migration.FUNCTION_SQL
        assert f")[{density.K}]" in body  # the k-th nearest
        assert "3000.0 / cos(" in body and f", {density.CAP_M})" in body
        assert (
            f"<= {density.PAIR_BUDGET}" in body and f"> {density.PAIR_BUDGET}" in body
        )
        assert f"iso_cell := {density.ISOLATION_CELL_M}.0 / cos(" in body
        assert (
            density.ISOLATION_FIELD == "isolation_m" and body.count("isolation_m") >= 7
        )


class Test0079ReversePurges:
    def test_reverse_restores_0078_and_purges(self) -> None:
        import importlib

        from django.db import migrations

        migration = importlib.import_module(
            "server.apps.geometries.migrations.0079_tile_isolation_stage"
        )
        operations = migration.Migration.operations
        assert operations[0].sql == migration.CACHE_PURGE_SQL
        assert operations[0].reverse_sql == migration.CACHE_PURGE_SQL
        assert operations[1].sql == migration.FUNCTION_SQL
        assert "isolation_m" not in operations[1].reverse_sql
        assert operations[-1].sql == migration.CACHE_PURGE_SQL
        assert operations[-1].reverse_sql is migrations.RunSQL.noop
        # the membership helper is not re-created
        assert (
            "CREATE OR REPLACE FUNCTION geoplaces_cluster_membership"
            not in migration.FUNCTION_SQL
        )
