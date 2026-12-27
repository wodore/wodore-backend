"""The POI families' passive basemap presence (openspec map-style-templates,
PR C — requirement "Shared POI presence template").

One ``role=presence`` row per approved family (restaurant,
health_and_emergency, outdoor_services) binds the shared ``poi-presence``
template; the wodore vector basemaps compose the blocks below their
keeper-label band. The pure contracts of the template — block shape,
per-family namespace, tile URL and sprite entry equal to the overlay's,
composition order — live in ``test_map_seed_templates``; these tests pin
the seeded rows, their wiring, the served composition, the subset rule
and the version rotation on a real database (one ``map_seed`` per test:
a run costs ~30 s).
"""

from __future__ import annotations

from typing import Any

import pytest

from tests.apps.basemaps.test_style_profiles import (
    PRESENCE_HALTS_STACK,
    PRESENCE_LOW_STACK,
    PRESENCE_STACK,
)

from django.core.cache import cache
from django.core.management import call_command
from django.test import Client

from server.apps.basemaps import binding
from server.apps.basemaps import seed_lib as lib
from server.apps.basemaps.models import MapLayer, MapStyleTemplate

FAMILIES = lib.POI_PRESENCE_FAMILIES
WODORE_BASEMAPS = (
    "wd-outdoor-base-mtk-hill",
    "wd-outdoor-base-mtk",
    "wd-outdoor-base-ofm-hill",
)


def _served(slug: str, profile: str = "full") -> dict[str, Any]:
    response = Client().get(f"/v1/map/styles/{slug}.json?profile={profile}")
    assert response.status_code == 200, (slug, response.status_code)
    return response.json()


def _tile_query(document: dict[str, Any], source: str) -> str:
    """The query string of a source's tile URL — without the serve-time
    asset version the overlay and the presence both append."""
    tiles: str = document["sources"][source]["tiles"][0]
    query = tiles.partition("?")[2]
    return "&".join(part for part in query.split("&") if not part.startswith("v="))


@pytest.mark.django_db
class TestPoiPresenceServing:
    def test_rows_wiring_and_composition(self) -> None:
        call_command("map_seed", verbosity=0)
        template = MapStyleTemplate.objects.get(slug="poi-presence", profile="full")
        assert template.seed_state() == "seeded"
        for family in FAMILIES:
            row = MapLayer.objects.get(slug=f"{family}-presence")
            assert row.role == "presence"
            assert (row.spec, row.profile) == ("medium", "full")
            assert row.min_zoom == lib.poi_presence_floor(family)
            assert row.slot is None  # the keeper-band placement, never a slot
            assert row.style is None and row.style_template == template
            assert row.style_bindings == lib.poi_presence_bindings(family)
            assert row.is_active and row.seed_state() == "seeded"
            assert list(row.attributions.values_list("slug", flat=True)) == [
                "openstreetmap"
            ]
        # composition stays the explicit opt-in: the three wodore vector
        # basemaps link all five presences, nothing else does
        linked = {
            basemap.slug: set(basemap.presence_layers.values_list("slug", flat=True))
            for basemap in MapLayer.objects.filter(
                presence_layers__isnull=False
            ).distinct()
        }
        assert linked == {
            basemap: {
                "transport-stops-presence",
                "accommodations-presence",
                *{f"{family}-presence" for family in FAMILIES},
            }
            for basemap in WODORE_BASEMAPS
        }
        # presence rows are composition internals: no catalog entry, 404
        client = Client()
        slugs = {entry["slug"] for entry in client.get("/v1/map/layers").json()["data"]}
        assert not slugs & {f"{family}-presence" for family in FAMILIES}
        assert set(FAMILIES) <= slugs  # the overlays themselves are listed
        assert client.get("/v1/map/layers/restaurant-presence").status_code == 404

        # the composed basemaps carry the blocks in serve order, below the
        # keeper band; ids are unique; five packs ride along
        overlays = {family: _served(family) for family in FAMILIES}
        for basemap in WODORE_BASEMAPS:
            document = _served(basemap)
            ids = [layer["id"] for layer in document["layers"]]
            # the HIGH tier ends at the presence cap: below the rank-≥15
            # labels on MTK, below the keepers on the (unsplit) fallback —
            # where the plain halts sit right under the keeper band
            # (advisor 2026-12-27; the full stack is pinned in
            # test_style_profiles)
            if "place_point_label_rank_3_ge15" in ids:
                cap = ids.index("place_point_label_rank_3_ge15")
            else:
                cap = ids.index(PRESENCE_HALTS_STACK[0])
                assert ids[cap : cap + len(PRESENCE_HALTS_STACK)] == (
                    PRESENCE_HALTS_STACK
                )
            assert ids[cap - len(PRESENCE_STACK) : cap] == PRESENCE_STACK
            assert set(PRESENCE_LOW_STACK) <= set(ids[: cap - len(PRESENCE_STACK)])
            assert len(ids) == len(set(ids))
            sprites = {sprite["id"]: sprite["url"] for sprite in document["sprite"]}
            for family in FAMILIES:
                source = f"wd-basemap-{family}"
                # scenario "Presence tile URL equals the overlay's": same
                # query (category_tree, fields, band zooms, cache TTL),
                # same sprite entry — the overlay reuses the tiles and the
                # pack the presence already fetched
                assert _tile_query(document, source) == _tile_query(
                    overlays[family], f"wd-{family}"
                )
                assert "cache_ttl_days=1" in _tile_query(document, source)
                assert (
                    f"cluster_max_zoom={lib.POI_BINDINGS[family]['cluster_max_zoom']}"
                    in _tile_query(document, source)
                )
                assert (
                    sprites[f"wd-sdf-{family}"] == overlays[family]["sprite"][0]["url"]
                )
                block = {
                    layer["id"]: layer
                    for layer in document["layers"]
                    if layer["id"].startswith(f"wd-basemap-{family}-")
                }
                # plate, twin, icons from the row's floor (the primary
                # band); the names ride the icon layer (text-size 0 below
                # the label zoom), never a layer of their own
                floor = lib.poi_presence_floor(family)
                assert block[f"wd-basemap-{family}-icons"]["minzoom"] == floor
                # the hover plate is a tap target: it exists exactly
                # where its icons draw (owner 2026-12-25: "I can click
                # stuff which is not visible")
                hover = block[f"wd-basemap-{family}-hover"]
                assert hover["minzoom"] == floor
                assert hover["filter"] == block[f"wd-basemap-{family}-icons"]["filter"]
                # the selection plate and its twin carry no floor (a
                # picked place shows its ring + icon below it)
                for layer_id in (
                    f"wd-basemap-{family}-selected",
                    f"wd-basemap-{family}-selected-icon",
                ):
                    assert "minzoom" not in block[layer_id], layer_id
                assert f"wd-basemap-{family}-labels" not in block

    def test_template_edit_rotates_and_subset_stays_uncomposed(self) -> None:
        call_command("map_seed", verbosity=0)
        client = Client()
        cache.clear()
        before_header = client.get(
            "/v1/map/styles/wd-outdoor-base-mtk-hill.json"
        ).headers["X-Map-Style-Version"]
        before_catalog = client.get("/v1/map/layers/wd-outdoor-base-mtk-hill").json()[
            "style_version"
        ]
        assert before_header == before_catalog

        # scenario "Subset basemaps stay uncomposed": whatever a subset
        # basemap row links, its document carries no presence layers
        subset = MapLayer.objects.get(slug="world-topo", spec="high", profile="subset")
        assert subset.style is not None
        subset.presence_layers.set(MapLayer.objects.filter(role="presence"))
        assert not [
            layer
            for layer in _served("world-topo", "subset")["layers"]
            if layer["id"].startswith("wd-basemap-")
        ]
        subset.presence_layers.clear()

        # scenario "Presence template edit rotates the composed basemaps":
        # a template edit reaches every basemap composing a bound row —
        # no presence row and no basemap row is touched
        template = MapStyleTemplate.objects.get(slug="poi-presence", profile="full")
        touched = MapLayer.objects.filter(
            slug__in=[*WODORE_BASEMAPS, *(f"{family}-presence" for family in FAMILIES)]
        ).values_list("pk", "modified")
        before = {slug: _served(slug) for slug in WODORE_BASEMAPS}
        edited = binding.copy_document(template.document)
        icons = next(
            layer
            for layer in edited["layers"]
            if layer["id"] == "wd-basemap-{{layer.family}}-icons"
        )
        icons["layout"]["icon-size"][4] = 0.9
        MapStyleTemplate.objects.filter(pk=template.pk).update(document=edited)
        cache.clear()
        for slug in WODORE_BASEMAPS:
            response = client.get(f"/v1/map/styles/{slug}.json")
            assert response.headers["X-Map-Style-Version"] != before_header
            assert (
                client.get(f"/v1/map/layers/{slug}").json()["style_version"]
                != before_catalog
            )
            after = response.json()
            assert after != before[slug]
            for family in FAMILIES:
                icon = next(
                    layer
                    for layer in after["layers"]
                    if layer["id"] == f"wd-basemap-{family}-icons"
                )
                assert icon["layout"]["icon-size"][4] == 0.9
        assert sorted(touched) == sorted(
            MapLayer.objects.filter(
                slug__in=[
                    *WODORE_BASEMAPS,
                    *(f"{family}-presence" for family in FAMILIES),
                ]
            ).values_list("pk", "modified")
        )
