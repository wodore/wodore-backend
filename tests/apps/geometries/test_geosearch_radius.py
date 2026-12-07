"""Commons geosearch must send ggsradius in METERS (MediaWiki bounds 10–10000).

The old code converted the endpoint's meter radius to kilometers — out of
range for every query, so the generator errored and geosearch silently
returned nothing (nearby Wikimedia images were limited to P18/category
results; the geosearch fallback never contributed).
"""

import asyncio
import re
from typing import Any, ClassVar, Self

import pytest

from server.apps.geometries.providers.wikimedia_commons import (
    WikimediaCommonsProvider,
)


class _Response:
    def __init__(self, payload: dict[str, Any]) -> None:
        self._payload = payload

    def raise_for_status(self) -> None:
        pass

    def json(self) -> dict[str, Any]:
        return self._payload


class _FakeAsyncClient:
    """Records every GET's params; answers with an empty page set."""

    calls: ClassVar[list[dict[str, Any]]] = []

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        pass

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *exc: object) -> None:
        pass

    async def get(self, url: str, params: dict[str, Any]) -> _Response:
        _FakeAsyncClient.calls.append(params)
        return _Response({"query": {"pages": {}}})


class _FakeHttpx:
    AsyncClient = _FakeAsyncClient


def _ggsradius_values(radius_m: float) -> list[Any]:
    """Run one geosearch fetch; return the ggsradius of every API call."""
    _FakeAsyncClient.calls = []
    provider = WikimediaCommonsProvider()
    asyncio.run(
        provider._fetch_commons_geosearch(
            lat=46.0,
            lon=7.75,
            radius=radius_m,
            limit=10,
            place_qids=set(),
            httpx=_FakeHttpx,
        )
    )
    assert _FakeAsyncClient.calls, "provider made no API calls"
    return [c["ggsradius"] for c in _FakeAsyncClient.calls]


class TestGeosearchRadiusUnit:
    def test_meters_passed_through(self):
        # 5000 m must stay 5000 — the old code sent 5 (km), which the API
        # rejects as out of range (10–10000), silently emptying geosearch.
        values = _ggsradius_values(5000)
        assert set(values) == {5000}

        assert len(values) == 3  # metadata pass + two thumb-bucket passes

    def test_clamped_to_api_maximum(self):
        assert set(_ggsradius_values(15000)) == {10000}

    def test_clamped_to_api_minimum(self):
        assert set(_ggsradius_values(5)) == {10}

    def test_all_passes_share_the_radius(self):
        values = _ggsradius_values(3000)
        assert len(set(values)) == 1


class TestGeosearchRadiusIntTyping:
    """The image endpoints take a pydantic ``float`` radius; MediaWiki
    integer params must receive ints. ``ggsradius=300.0`` answers HTTP
    200 with ``{"error": {"code": "badinteger"}}`` and zero results —
    observed live against commons.wikimedia.org — and was silently
    cached as an empty provider run for the 7-day TTL."""

    def test_float_endpoint_radius_sent_as_int(self):
        values = _ggsradius_values(300.0)
        assert set(values) == {300}
        assert all(isinstance(v, int) for v in values)

    def test_float_radius_clamps_to_int_bounds(self):
        assert set(_ggsradius_values(15000.0)) == {10000}
        assert set(_ggsradius_values(5.5)) == {10}


class TestProviderCacheKeyRadius:
    """Float radii forked the provider cache into int-key and float-key
    spaces (endpoint path poisoned the float half with empty entries).
    The cache key normalizes to int so both callers share one space."""

    def test_float_and_int_radius_share_key(self):
        provider = WikimediaCommonsProvider()
        key_float = provider._get_cache_key(46.0, 7.75, 300.0)
        key_int = provider._get_cache_key(46.0, 7.75, 300)
        assert key_float == key_int
        assert "300.0" not in key_float
        assert ":300:" in key_float


class _ErrorAsyncClient:
    """Answers every request with a MediaWiki error document and HTTP 200."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        pass

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *exc: object) -> None:
        pass

    async def get(self, url: str, params: dict[str, Any]) -> _Response:
        return _Response({"error": {"code": "badinteger", "info": "not an integer"}})


class _ErrorHttpx:
    AsyncClient = _ErrorAsyncClient


class TestMediaWikiErrorSurfaces:
    """MediaWiki reports bad parameters as HTTP 200 + ``{"error": ...}``;
    ``raise_for_status`` does not catch that. The fetchers must raise so
    the per-strategy handlers log the failure instead of silently
    contributing zero results."""

    def test_geosearch_error_raises(self):
        provider = WikimediaCommonsProvider()
        with pytest.raises(RuntimeError, match="badinteger"):
            asyncio.run(
                provider._fetch_commons_geosearch(
                    lat=46.0,
                    lon=7.75,
                    radius=300.0,
                    limit=10,
                    place_qids=set(),
                    httpx=_ErrorHttpx,
                )
            )

    def test_categorymembers_error_raises(self):
        provider = WikimediaCommonsProvider()
        with pytest.raises(RuntimeError, match="badinteger"):
            asyncio.run(
                provider._fetch_commons_category_images(
                    category_name="Testhütte",
                    lat=46.0,
                    lon=7.75,
                    limit=10,
                    httpx=_ErrorHttpx,
                )
            )

    def test_metadata_error_is_skipped(self):
        # The per-image metadata fetch is best-effort: an error answer is
        # logged and the image skipped (None), never a hard failure.
        provider = WikimediaCommonsProvider()
        result = asyncio.run(
            provider._fetch_commons_metadata("File:Test.jpg", _ErrorAsyncClient())
        )
        assert result is None

    def test_thumb_bucket_error_is_skipped(self):
        # Thumb-bucket passes are an enhancement; on error the caller
        # falls back to the smaller buckets (empty map).
        provider = WikimediaCommonsProvider()
        result = asyncio.run(
            provider._fetch_thumb_bucket(
                _ErrorAsyncClient(),
                {"action": "query", "iiurlwidth": 500},
                1920,
            )
        )
        assert result == {}


class TestWikidataSpatialRadius:
    """The spatial SPARQL fallback must honor the requested radius.

    A known hut's own images come via the direct-QID path (radius-
    independent); the spatial query is a fallback and must not sweep
    neighboring huts. Old behavior: floor of 1 km.
    """

    def _radius_in_query(self, radius_m: float) -> float:
        _FakeAsyncClient.calls = []
        provider = WikimediaCommonsProvider()
        asyncio.run(
            provider._fetch_wikidata_spatial(
                lat=46.0,
                lon=7.75,
                radius=radius_m,
                limit=10,
                place_qids=set(),
                httpx=_FakeHttpx,
            )
        )
        assert _FakeAsyncClient.calls, "provider made no API calls"
        query = str(_FakeAsyncClient.calls[0].get("query", ""))
        match = re.search(r'wikibase:radius "([\d.]+)"', query)
        assert match, "radius missing from SPARQL query"
        return float(match.group(1))

    def test_requested_radius_honored(self):
        assert self._radius_in_query(50) == pytest.approx(0.05)

    def test_floor_at_50m(self):
        assert self._radius_in_query(10) == pytest.approx(0.05)

    def test_larger_radius_passed_through(self):
        assert self._radius_in_query(250) == pytest.approx(0.25)


class _CategoryPage:
    """Canned Commons API responses for category member + metadata calls."""

    # (title, lat, lon) — lon None means "no geotag"
    members: ClassVar[list[tuple[str, float | None, float | None]]] = []


class _SparqlPage:
    """Canned Wikidata SPARQL bindings for the direct-QID path."""

    bindings: ClassVar[list[dict[str, Any]]] = []


class _DispatchingFakeClient:
    """Answers categorymembers listings and per-title metadata requests."""

    def __init__(self, *args: object, **kwargs: object) -> None:
        pass

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *exc: object) -> None:
        pass

    async def get(self, url: str, params: dict[str, Any]) -> _Response:
        if "query" in params:  # Wikidata SPARQL
            return _Response({"results": {"bindings": _SparqlPage.bindings}})
        if params.get("list") == "categorymembers":
            return _Response(
                {
                    "query": {
                        "categorymembers": [
                            {"title": t} for t, _, _ in _CategoryPage.members
                        ]
                    }
                }
            )
        title = params.get("titles", "")
        meta = {t: (la, lo) for t, la, lo in _CategoryPage.members}.get(title)
        if meta is None:
            return _Response({"query": {"pages": {"-1": {"title": title}}}})
        lat, lon = meta
        page: dict[str, Any] = {
            "title": title,
            "imageinfo": [
                {
                    "url": "https://upload.wikimedia.org/wikipedia/commons/a/ab/Huette.jpg",
                    "thumburl": (
                        "https://upload.wikimedia.org/wikipedia/commons/thumb/a/ab/"
                        "Huette.jpg/500px-Huette.jpg"
                    ),
                    "width": 4000,
                    "height": 3000,
                    "size": 5_000_000,
                    "mime": "image/jpeg",
                    "extmetadata": {},
                }
            ],
        }
        if lat is not None and lon is not None:
            page["coordinates"] = [{"lat": lat, "lon": lon}]
        return _Response({"query": {"pages": {"1": page}}})


class _DispatchingHttpx:
    AsyncClient = _DispatchingFakeClient


class TestCategoryImageDistance:
    """Category members: drop far geotags, keep untagged, true distances."""

    def _fetch(self, members: list[Any], lat: float = 46.5, lon: float = 7.5):
        _CategoryPage.members = members
        provider = WikimediaCommonsProvider()
        return asyncio.run(
            provider._fetch_commons_category_images(
                category_name="Testhütte",
                lat=lat,
                lon=lon,
                limit=10,
                httpx=_DispatchingHttpx,
            )
        )

    def test_far_geotag_dropped(self):
        results = self._fetch([("File:Far.jpg", 46.55, 7.5)])  # ~5.5 km
        assert [r.source_id for r in results] == []

    def test_near_geotag_kept_with_true_distance(self):
        results = self._fetch([("File:Near.jpg", 46.501, 7.5)])  # ~111 m
        assert len(results) == 1
        assert 90 < results[0].distance_m < 130

    def test_untagged_kept_with_zero_distance(self):
        results = self._fetch([("File:Untagged.jpg", None, None)])
        assert len(results) == 1
        assert results[0].distance_m == 0.0

    def test_boundary_at_500m(self):
        # 0.0044° lat ≈ 490 m — inside; 0.006° ≈ 667 m — outside
        results = self._fetch(
            [("File:At500m.jpg", 46.5044, 7.5), ("File:Over500m.jpg", 46.506, 7.5)]
        )
        assert [r.source_id for r in results] == ["File:At500m.jpg"]


class TestQidQueryCoordinates:
    """Regression: the direct-QID path must thread the query coordinates.

    The category-distance change fed geotag distances through
    ``_create_image_result`` while the QID path still passed (0, 0) as the
    query point — P18 distances came out as haversine-vs-Null-Island
    (~5,212 km) and the category filter, centered at (0, 0), dropped every
    geotagged category member.
    """

    def _fetch(self):
        _SparqlPage.bindings = [
            {
                "item": {"value": "http://www.wikidata.org/entity/Q123"},
                "image": {
                    "value": (
                        "http://commons.wikimedia.org/wiki/Special:FilePath/Huette.jpg"
                    )
                },
                "category": {"value": "Testcat"},
            }
        ]
        _CategoryPage.members = [
            ("File:Huette.jpg", 46.501, 7.5),  # P18 image, ~111 m from query
            ("File:CatNear.jpg", 46.502, 7.5),  # category member, ~222 m
            ("File:CatFar.jpg", 46.55, 7.5),  # category member, ~5.5 km
        ]
        provider = WikimediaCommonsProvider()
        return asyncio.run(
            provider._fetch_wikidata_by_qids(
                {"Q123"}, lat=46.5, lon=7.5, limit=10, httpx=_DispatchingHttpx
            )
        )

    def test_p18_distance_uses_query_coords(self):
        results = self._fetch()
        p18 = next(r for r in results if r.source_id == "File:Huette.jpg")
        assert 90 < p18.distance_m < 130  # true distance, not 5,212 km

    def test_category_filter_centered_on_query(self):
        results = self._fetch()
        ids = [r.source_id for r in results]
        assert "File:CatNear.jpg" in ids
        assert "File:CatFar.jpg" not in ids
