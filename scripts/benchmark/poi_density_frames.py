"""Per-frame eligible POI counts and isolation quantiles (openspec
``poi-density-rank``, task 1.9) — the probe of design D1–D3, on real data.

For every centre (Bern, Zürich, Kandersteg, Eyholz) and zoom 12–17: the
places of each family inside a 360 × 800 CSS px phone frame centred on the
centre, the per-family isolation quantiles of the frame's halo from the
Python port (``geometries.config.density.isolation_values`` — the parity
reference of the tile function's stage), and the ELIGIBLE presence icons
per frame under two policies:

* ``today`` — the presence gates of ``seed_lib.POI_PRESENCE_SPECS`` (the
  zoom × importance ladders, the kind splits, the floors);
* ``density`` — the family's kind floor for the importance clause and the
  proposal's density ladder (``seed_lib.POI_DENSITY_LADDERS``, the
  presence stops): ``importance >= floor AND isolation >= ladder(zoom)``
  from the presence's floor (``--restaurant-floor-14`` moves the
  restaurant presence floor z15 → z14 as the proposal asks).

``--compare-tiles`` runs the same frame places through
``get_geoplaces_for_tiles`` (the tile of the frame centre, ``fields``
naming ``isolation_m``, the family's floor) and reports every difference
from the port — the parity check on real data.

Usage (lane DB, needs the function of geometries.0079 for --compare-tiles):
    scripts/lane-run.sh .venv/bin/python scripts/benchmark/poi_density_frames.py
    scripts/lane-run.sh .venv/bin/python scripts/benchmark/poi_density_frames.py --families restaurant,tourism
    scripts/lane-run.sh .venv/bin/python scripts/benchmark/poi_density_frames.py --compare-tiles --restaurant-floor-14
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
from typing import Any

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "server.settings")
# the repo root (the MVT decoder lives in the sibling tile benchmark)
sys.path.insert(
    0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
)

import django

django.setup()

import numpy as np

from django.db import connection

from server.apps.basemaps import seed_lib as lib
from server.apps.geometries.config import density

CENTRES: dict[str, tuple[float, float]] = {
    "bern": (7.4474, 46.9480),
    "zurich": (8.5410, 47.3769),
    "kandersteg": (7.6700, 46.4950),
    "eyholz": (7.8800, 46.2950),
}
ZOOMS = (12, 13, 14, 15, 16, 17)
FRAME_W_PX, FRAME_H_PX = 360, 800
TILE_PX = 512  # MapLibre's tile size at 512 px (the frontend's)
EARTH_CIRCUMFERENCE_M = 40075016.686


def metres_per_pixel(zoom: float, lat: float) -> float:
    return EARTH_CIRCUMFERENCE_M * math.cos(math.radians(lat)) / (TILE_PX * 2**zoom)


PLACES_SQL = """
SELECT gp.id, gp.slug, ST_X(gp.location) AS lon, ST_Y(gp.location) AS lat, gp.importance,
       COALESCE((
         SELECT cat.identifier
         FROM geometries_geoplace_category gpc
         JOIN categories_category cat ON gpc.category_id = cat.id
         WHERE gpc.geo_place_id = gp.id
         ORDER BY (gpc.category_id = gp.kind_id) DESC, cat."order", cat.id
         LIMIT 1
       ), '') AS category_identifier
FROM geometries_geoplace gp
WHERE gp.is_public = true AND gp.is_active = true
  AND gp.location && ST_MakeEnvelope(%(x0)s, %(y0)s, %(x1)s, %(y1)s, 4326)
  AND EXISTS (SELECT 1 FROM geometries_geoplace_category gpc WHERE gpc.geo_place_id = gp.id)
  AND gp.id IN (
    SELECT gpc.geo_place_id FROM geometries_geoplace_category gpc
    JOIN categories_category cat ON gpc.category_id = cat.id
    LEFT JOIN categories_category parent ON cat.parent_id = parent.id
    LEFT JOIN categories_category grandparent ON parent.parent_id = grandparent.id
    WHERE cat.slug = ANY(%(family)s) OR parent.slug = ANY(%(family)s)
       OR grandparent.slug = ANY(%(family)s)
  )
"""


def load_places(
    family: str, lon: float, lat: float, halo_m: float
) -> list[dict[str, Any]]:
    """The family's visible places within ``halo_m`` of the centre (lon/lat
    box from the metres at this latitude)."""
    coslat = math.cos(math.radians(lat))
    dlat = halo_m / 111320.0
    dlon = dlat / coslat
    with connection.cursor() as cur:
        cur.execute(
            PLACES_SQL,
            {
                "x0": lon - dlon,
                "y0": lat - dlat,
                "x1": lon + dlon,
                "y1": lat + dlat,
                "family": [family],
            },
        )
        rows = cur.fetchall()
    return [
        {
            "id": int(r[0]),
            "slug": r[1],
            "lon": float(r[2]),
            "lat": float(r[3]),
            "importance": int(r[4]),
            "category_identifier": r[5],
        }
        for r in rows
    ]


# ── the gate evaluators (ports of the tests' ``_matches``) ─────────────


def _eval(node: Any, zoom: float, props: dict[str, Any]) -> Any:
    if not isinstance(node, list):
        return node
    op, *args = node
    if op == "zoom":
        return zoom
    if op == "get":
        return props.get(args[0])
    if op == "all":
        return all(_eval(a, zoom, props) for a in args)
    if op == "any":
        return any(_eval(a, zoom, props) for a in args)
    if op == "has":
        return args[0] in props
    if op == "coalesce":
        return next((v for a in args if (v := _eval(a, zoom, props)) is not None), None)
    if op == "case":
        *pairs, fallback = args
        for cond, value in zip(pairs[::2], pairs[1::2], strict=True):
            if _eval(cond, zoom, props):
                return _eval(value, zoom, props)
        return _eval(fallback, zoom, props)
    if op == "step":
        value = _eval(args[0], zoom, props)
        result = args[1]
        for stop_zoom, output in zip(args[2::2], args[3::2], strict=False):
            if value >= stop_zoom:
                result = output
        return result
    if op == "match":
        value = _eval(args[0], zoom, props)
        labels, outputs = args[1], args[2:]
        return (
            _eval(outputs[0], zoom, props)
            if value in labels
            else _eval(outputs[-1], zoom, props)
        )
    if op == "length":
        return len(_eval(args[0], zoom, props))
    if op in ("==", "!=", ">", ">=", "<", "<="):
        left, right = _eval(args[0], zoom, props), _eval(args[1], zoom, props)
        return {
            "==": left == right,
            "!=": left != right,
            ">": left > right,
            ">=": left >= right,
            "<": left < right,
            "<=": left <= right,
        }[op]  # type: ignore[no-any-return]
    raise AssertionError(op)


def matches(filt: Any, zoom: float, **props: Any) -> bool:
    return bool(_eval(filt, zoom, props))


def today_eligible(
    family: str, place: dict[str, Any], zoom: float, restaurant_floor: int | None
) -> bool:
    """The presence gates of the seed (every band whose floor is reached)."""
    spec = lib.POI_PRESENCE_SPECS.get(family)
    if spec is None:
        return False
    bands = [spec.primary] + ([spec.minor] if spec.minor is not None else [])
    for band in bands:
        if band.match_nothing:
            continue
        floor = band.min_zoom
        if (
            family == "restaurant"
            and restaurant_floor is not None
            and band is spec.primary
        ):
            floor = restaurant_floor
        if zoom < floor:
            continue
        if matches(
            band.filter(),
            zoom,
            count=1,
            importance=place["importance"],
            category_identifier=place["category_identifier"],
        ):
            return True
    return False


def density_eligible(
    family: str,
    place: dict[str, Any],
    zoom: float,
    restaurant_floor: int | None,
    *,
    overlay_ladder: bool = False,
) -> bool:
    """The proposal's policy: the kind floor for the importance clause and
    the density ladder (the presence's — or with ``overlay_ladder`` the
    overlay's, one zoom earlier: the design's measured table used it) from
    the presence's floor (``restaurant_floor`` moves the restaurant's)."""
    spec = lib.POI_PRESENCE_SPECS.get(family)
    if spec is None:
        return False
    band = (
        spec.minor
        if (spec.minor is not None and spec.primary.match_nothing)
        else spec.primary
    )
    floor_zoom = band.min_zoom
    if family == "restaurant" and restaurant_floor is not None:
        floor_zoom = restaurant_floor
    if zoom < floor_zoom:
        return False
    ladder = lib.POI_DENSITY_LADDERS[family][0 if overlay_ladder else 1]
    threshold = next((t for z, t in reversed(ladder) if zoom >= z), ladder[0][1])
    floor = lib.POI_ISOLATION_FLOORS[family]
    return (
        place["importance"] >= floor
        and int(place.get("isolation_m", density.CAP_M)) >= threshold
    )


# ── the frame ─────────────────────────────────────────────────────────


def frame_bbox(
    lon: float, lat: float, zoom: float
) -> tuple[float, float, float, float]:
    """(x0, y0, x1, y1) Web-Mercator of a 360x800 px frame centred here."""
    res = metres_per_pixel(zoom, lat)
    cx, cy = density.web_mercator(lon, lat)
    return (
        cx - FRAME_W_PX / 2 * res,
        cy - FRAME_H_PX / 2 * res,
        cx + FRAME_W_PX / 2 * res,
        cy + FRAME_H_PX / 2 * res,
    )


def isolation_of(
    frame: list[dict[str, Any]], halo: list[dict[str, Any]], floor: int
) -> None:
    """Sets ``isolation_m`` on every frame place: the port of the stage
    (k nearest drawable colleagues — importance >= floor — inside the cap)."""
    drawable = [p for p in halo if p["importance"] >= floor]
    if not frame:
        return
    fx = np.array([density.web_mercator(p["lon"], p["lat"])[0] for p in frame])
    fy = np.array([density.web_mercator(p["lon"], p["lat"])[1] for p in frame])
    fcos = np.array([math.cos(math.radians(p["lat"])) for p in frame])
    fids = np.array([p["id"] for p in frame], dtype=np.int64)
    if drawable:
        hx = np.array([density.web_mercator(p["lon"], p["lat"])[0] for p in drawable])
        hy = np.array([density.web_mercator(p["lon"], p["lat"])[1] for p in drawable])
        hids = np.array([p["id"] for p in drawable], dtype=np.int64)
    else:
        hx = hy = np.array([])
        hids = np.array([], dtype=np.int64)
    values = density.isolation_values(fx, fy, fcos, hx, hy, fids, hids)
    for place, value in zip(frame, values, strict=True):
        place["isolation_m"] = int(value)


def tile_xy(lon: float, lat: float, zoom: int) -> tuple[int, int]:
    n = 1 << zoom
    x = math.floor((lon + 180) / 360 * n)
    lat_rad = math.radians(lat)
    y = math.floor(
        (1 - math.log(math.tan(lat_rad) + 1 / math.cos(lat_rad)) / math.pi) / 2 * n
    )
    return x, y


def compare_tiles(
    family: str, frame: list[dict[str, Any]], floor: int, zoom: int
) -> dict[str, Any]:
    """The frame places through the tile function with the field and the
    floor (the tile of every frame place) — differences from the port."""
    from scripts.benchmark.poi_isolation_tiles import decode_mvt

    seen: set[tuple[int, int]] = set()
    for place in frame:
        x, y = tile_xy(place["lon"], place["lat"], zoom)
        if (x, y) in seen:
            continue
        seen.add((x, y))
        params = {
            "category_tree": family,
            "fields": "color,importance,count,name,slug,isolation_m",
            "isolation_floor": floor,
            "cache_ttl_days": 0,
        }
        with connection.cursor() as cur:
            cur.execute(
                "SELECT get_geoplaces_for_tiles(%s, %s, %s, %s::jsonb)",
                [zoom, x, y, json.dumps(params)],
            )
            tile = cur.fetchone()[0]
        for feature in decode_mvt(bytes(tile)) if tile else []:
            if feature.get("count") == 1 and "isolation_m" in feature:
                by_slug = {p["slug"]: p for p in frame}
                place = by_slug.get(feature.get("slug"))
                if place is not None:
                    got = int(feature["isolation_m"])
                    place["tile_isolation_m"] = got
    compared = [p for p in frame if "tile_isolation_m" in p]
    diffs = [
        (p["slug"], int(p["isolation_m"]), p["tile_isolation_m"])
        for p in compared
        if int(p["isolation_m"]) != p["tile_isolation_m"]
    ]
    return {
        "compared": len(compared),
        "differences": len(diffs),
        "examples": diffs[:5],
        "max_abs_diff": max((abs(a - b) for _, a, b in diffs), default=0),
    }


# ── main ──────────────────────────────────────────────────────────────


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--centres", default=",".join(CENTRES))
    parser.add_argument("--families", default=",".join(lib.POI_PRESENCE_FAMILIES))
    parser.add_argument("--zooms", default=",".join(str(z) for z in ZOOMS))
    parser.add_argument(
        "--restaurant-floor-14",
        action="store_true",
        help="the proposal's restaurant presence floor z15 -> z14",
    )
    parser.add_argument(
        "--compare-tiles",
        action="store_true",
        help="run the frame places through the tile function (needs geometries.0079)",
    )
    parser.add_argument("--json", help="write the results to this file")
    args = parser.parse_args()
    restaurant_floor = 14 if args.restaurant_floor_14 else None
    families = args.families.split(",")
    zooms = [int(z) for z in args.zooms.split(",")]
    results: dict[str, Any] = {"frames": {}, "quantiles": {}}
    print(
        f"eligible presence icons per 360x800 px frame (before collision culling) — today vs density (floors {dict(lib.POI_ISOLATION_FLOORS)}; restaurant floor {'z14' if restaurant_floor else 'today'})"
    )
    for centre_name in args.centres.split(","):
        lon, lat = CENTRES[centre_name]
        totals: dict[int, dict[str, int]] = {
            z: {"frame": 0, "today": 0, "density": 0, "density_overlay_ladder": 0}
            for z in zooms
        }
        print(f"\n=== {centre_name} ({lon}, {lat})")
        print(
            f"  {'family':22s} {'z':>2s}  {'frame':>5s}  today  density  (overlay ladder)"
        )
        for family in families:
            spec = lib.POI_PRESENCE_SPECS[family]
            floor_zoom = (
                restaurant_floor
                if (family == "restaurant" and restaurant_floor is not None)
                else (
                    spec.minor
                    if (spec.minor is not None and spec.primary.match_nothing)
                    else spec.primary
                ).min_zoom
            )
            # the halo: 3 km around the frame at the lowest zoom (the widest)
            res0 = metres_per_pixel(min(zooms), lat)
            reach = max(FRAME_W_PX, FRAME_H_PX) / 2 * res0 + density.CAP_M
            halo = load_places(family, lon, lat, reach)
            floor = lib.POI_ISOLATION_FLOORS[family]
            drawable = [p for p in halo if p["importance"] >= floor]
            # per-family isolation quantiles over the drawable halo places
            if drawable:
                isolation_of(drawable, drawable, floor)
            values = sorted(int(p["isolation_m"]) for p in drawable) if drawable else []
            q = (
                {
                    f"p{int(p_ * 100)}": values[int(p_ * (len(values) - 1))]
                    for p_ in (0.1, 0.5, 0.9)
                }
                if values
                else {}
            )
            q["at_cap"] = sum(1 for v in values if v >= density.CAP_M)
            q["n"] = len(values)
            results["quantiles"][f"{centre_name}/{family}"] = q
            for zoom in zooms:
                x0, y0, x1, y1 = frame_bbox(lon, lat, zoom)
                frame = [
                    p
                    for p in halo
                    if x0 <= density.web_mercator(p["lon"], p["lat"])[0] <= x1
                    and y0 <= density.web_mercator(p["lon"], p["lat"])[1] <= y1
                ]
                isolation_of(frame, halo, floor)
                today = sum(
                    1
                    for p in frame
                    if today_eligible(family, p, zoom, restaurant_floor)
                )
                dense = sum(
                    1
                    for p in frame
                    if density_eligible(family, p, zoom, restaurant_floor)
                )
                dense_overlay = sum(
                    1
                    for p in frame
                    if density_eligible(
                        family, p, zoom, restaurant_floor, overlay_ladder=True
                    )
                )
                key = f"{centre_name}/{family}/z{zoom}"
                results["frames"][key] = {
                    "frame": len(frame),
                    "today": today,
                    "density": dense,
                    "density_overlay_ladder": dense_overlay,
                    "floor_zoom": floor_zoom,
                }
                for k in totals[zoom]:
                    totals[zoom][k] += results["frames"][key][k]
                if zoom >= floor_zoom or today:
                    print(
                        f"  {family:22s} {zoom:2d}  {len(frame):5d}  {today:5d}  {dense:6d}  {dense_overlay:6d}"
                    )
                if args.compare_tiles and frame and zoom >= floor_zoom:
                    cmp = compare_tiles(family, frame, floor, zoom)
                    results["frames"][key]["compare"] = cmp
                    if cmp["differences"]:
                        print(
                            f"     !! tile parity: {cmp['differences']} of {cmp['compared']} differ (max {cmp['max_abs_diff']} m): {cmp['examples']}"
                        )
            print(
                f"  {family:22s} isolation of drawable places in the halo (n={q['n']}): p10/p50/p90 {q.get('p10')}/{q.get('p50')}/{q.get('p90')}, at cap {q['at_cap']}"
            )
        results["frames"][f"{centre_name}/ALL/z"] = {str(z): totals[z] for z in zooms}
        print(
            "  TOTAL (all families)      "
            + "  ".join(
                f"z{z}: {totals[z]['today']}/{totals[z]['density']}/{totals[z]['density_overlay_ladder']}"
                for z in zooms
            )
            + "   (today / density / overlay ladder)"
        )
    if args.json:
        with open(args.json, "w") as fh:
            json.dump(results, fh, indent=1)
        print(f"\nresults → {args.json}")


if __name__ == "__main__":
    main()
