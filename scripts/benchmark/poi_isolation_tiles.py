"""Tile benchmark of the isolation stage (openspec ``poi-density-rank``, task 1.10).

Cold generation of ``get_geoplaces_for_tiles`` WITH and WITHOUT the stage
(``cache_ttl_days=0``, a fresh database session per run, wall time of the
function call, ≥ 20 interleaved runs, p50/p95) on real data — the lane DB
(a September snapshot: thresholds are starting points) or a staging dump.

Per tile: the emitted features, the halo rows (the family's drawable places
in the tile bbox expanded by the cap), the places the halo reads before the
family filter (``EXPLAIN (ANALYZE, BUFFERS)``: the rows of the bbox scan),
the index that serves ``location && halo``, and the stage's increment.

Modes:

* default — the cold-tile table, with and without the field;
* ``--halo`` — halo rows and time at half the cap, the cap, twice the cap;
* ``--compare`` — the design's alternatives on the same tiles, as
  standalone SQL over the same features and halo: the cross product of
  design D's first measurement (``cross``), the per-feature index kNN
  (``knn``, design D4 option C), the count-based early-out (``early-out``:
  twenty colleagues inside 250 m report 250 — approximate), and the
  function's own grid stage (measured through the function). Every variant
  is checked against the function's values (mismatches reported);
* ``--guard`` — a sweep over the frames' tiles (Bern, Zürich, Kandersteg,
  Eyholz, z12–16, 3×3 tiles, every family) counting the stage's WARNINGs
  at the current pair budget.

Usage (lane; needs the function of ``geometries.0079``):
    scripts/lane-run.sh .venv/bin/python scripts/benchmark/poi_isolation_tiles.py
    scripts/lane-run.sh .venv/bin/python scripts/benchmark/poi_isolation_tiles.py --runs 30
    scripts/lane-run.sh .venv/bin/python scripts/benchmark/poi_isolation_tiles.py --halo
    scripts/lane-run.sh .venv/bin/python scripts/benchmark/poi_isolation_tiles.py --compare
    scripts/lane-run.sh .venv/bin/python scripts/benchmark/poi_isolation_tiles.py --guard
"""

from __future__ import annotations

import argparse
import json
import math
import os
import struct
import time
from collections.abc import Iterator
from typing import Any

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "server.settings")

import django

django.setup()

import psycopg

from django.db import connection

from server.apps.basemaps import seed_lib as lib
from server.apps.geometries.config import density

#: The benchmark tiles (the frames' centres; the design's worst cases).
TILES: dict[str, tuple[float, float, int, str, int]] = {
    # name: (lon, lat, zoom, family, floor)
    "bern-z14-restaurant": (7.4474, 46.9480, 14, "restaurant", 48),
    "bern-z15-restaurant": (7.4474, 46.9480, 15, "restaurant", 48),
    "zurich-z14-restaurant": (8.5410, 47.3769, 14, "restaurant", 48),
    "zurich-z12-restaurant": (8.5410, 47.3769, 12, "restaurant", 48),
    "zurich-z14-utilities": (8.5410, 47.3769, 14, "utilities", 50),
    "zurich-z14-tourism": (8.5410, 47.3769, 14, "tourism", 50),
    "kandersteg-z12-restaurant": (7.6700, 46.4950, 12, "restaurant", 48),
    # the transition zone with the overlay's tile-URL parameters (z12 is
    # inside cluster_max_zoom 11 + 2: cluster features and the graduated twin)
    "zurich-z12-restaurant-transition": (8.5410, 47.3769, 12, "restaurant", 48),
    "kandersteg-z14-restaurant": (7.6700, 46.4950, 14, "restaurant", 48),
    "eyholz-z12-tourism": (7.8800, 46.2950, 12, "tourism", 50),
}
DEFAULT_TILES = (
    "bern-z14-restaurant",
    "bern-z15-restaurant",
    "zurich-z14-restaurant",
    "zurich-z12-restaurant-transition",
    "zurich-z14-utilities",
    "kandersteg-z12-restaurant",
)
CENTRES: dict[str, tuple[float, float]] = {
    "bern": (7.4474, 46.9480),
    "zurich": (8.5410, 47.3769),
    "kandersteg": (7.6700, 46.4950),
    "eyholz": (7.8800, 46.2950),
}
FIELDS = "color,importance,count,name,slug,isolation_m"


# ── MVT (protobuf wire format): feature count and properties ─────────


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
        else:
            value = buf[pos : pos + 8]
            pos += 8
        yield field, wtype, value


def decode_mvt(tile: bytes) -> list[dict[str, Any]]:
    """Feature property dicts of every layer in the tile (the tests' decoder)."""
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
            features.append(
                {keys[tags[i]]: values[tags[i + 1]] for i in range(0, len(tags) - 1, 2)}
            )
    return features


def tile_xy(lon: float, lat: float, zoom: int) -> tuple[int, int]:
    n = 1 << zoom
    x = math.floor((lon + 180) / 360 * n)
    lat_rad = math.radians(lat)
    y = math.floor(
        (1 - math.log(math.tan(lat_rad) + 1 / math.cos(lat_rad)) / math.pi) / 2 * n
    )
    return x, y


# ── sessions ──────────────────────────────────────────────────────────


Conn = psycopg.Connection[tuple[Any, ...]]


def fresh_connection() -> Conn:
    """A new database session (no cached plans, no tile cache reuse:
    every tile is generated cold)."""
    params = connection.get_connection_params()
    keep = {
        k: v
        for k, v in params.items()
        if k in ("host", "port", "dbname", "user", "password", "options")
    }
    return psycopg.connect(**keep, autocommit=True)  # type: ignore[no-matching-overload]  # psycopg's typed overload rejects dict-splatted kwargs


def run(
    cur: psycopg.Cursor[tuple[Any, ...]], sql: str, params: list[Any] | None = None
) -> list[tuple[Any, ...]]:
    """``execute`` + ``fetchall`` (one typed helper for the whole script)."""
    cur.execute(sql, params)  # type: ignore[no-matching-overload]  # see fresh_connection
    return list(cur.fetchall()) if cur.description is not None else []


def one(
    cur: psycopg.Cursor[tuple[Any, ...]], sql: str, params: list[Any] | None = None
) -> Any:
    rows = run(cur, sql, params)
    return rows[0][0] if rows else None


def tile_params(
    family: str, floor: int | None, *, with_field: bool, **extra: Any
) -> dict[str, Any]:
    params: dict[str, Any] = {
        "category_tree": family,
        "fields": FIELDS if with_field else FIELDS.replace(",isolation_m", ""),
        "cache_ttl_days": 0,
        **extra,
    }
    if with_field and floor is not None:
        params["isolation_floor"] = floor
    return params


def fetch_tile(conn: Conn, z: int, x: int, y: int, params: dict[str, Any]) -> bytes:
    with conn.cursor() as cur:
        tile = one(
            cur,
            "SELECT get_geoplaces_for_tiles(%s, %s, %s, %s::jsonb)",
            [z, x, y, json.dumps(params)],
        )
    return bytes(tile) if tile else b""


def cold_times(
    tile: tuple[int, int, int], params: dict[str, Any], runs: int
) -> list[float]:
    """Wall time of one cold generation per fresh session, ``runs`` times."""
    z, x, y = tile
    out: list[float] = []
    for _ in range(runs):
        with fresh_connection() as conn:
            t0 = time.perf_counter()
            fetch_tile(conn, z, x, y, params)
            out.append((time.perf_counter() - t0) * 1000)
    return out


def pct(values: list[float], q: float) -> float:
    if not values:
        return float("nan")
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, round(q * (len(ordered) - 1)))]


# ── the halo (standalone, for rows / plan / the --halo mode) ──────────


def halo_bbox_sql(z: int, x: int, y: int, cap: float) -> str:
    env = f"ST_Transform(ST_TileEnvelope({z},{x},{y}), 4326)"
    latmax = f"GREATEST(abs(ST_YMin({env})), abs(ST_YMax({env})))"
    e = f"({cap} / cos(radians({latmax})))"
    return f"ST_Envelope(ST_Transform(ST_Expand(ST_TileEnvelope({z},{x},{y}), {e}, {e}), 4326))"


HALO_SQL = """
SELECT gp.id, ST_X(ST_Transform(gp.location, 3857)) AS x, ST_Y(ST_Transform(gp.location, 3857)) AS y
FROM geometries_geoplace gp
WHERE gp.is_public = true AND gp.is_active = true
  AND gp.location && {bbox}
  AND gp.importance >= {floor}
  AND EXISTS (SELECT 1 FROM geometries_geoplace_category gpc WHERE gpc.geo_place_id = gp.id)
  AND gp.id IN (
    SELECT gpc.geo_place_id FROM geometries_geoplace_category gpc
    JOIN categories_category cat ON gpc.category_id = cat.id
    LEFT JOIN categories_category parent ON cat.parent_id = parent.id
    LEFT JOIN categories_category grandparent ON parent.parent_id = grandparent.id
    WHERE cat.slug = ANY(ARRAY[{family}]::text[])
       OR parent.slug = ANY(ARRAY[{family}]::text[])
       OR grandparent.slug = ANY(ARRAY[{family}]::text[])
  )
"""


def halo_scan(
    conn: Conn,
    z: int,
    x: int,
    y: int,
    family: str,
    floor: int,
    cap: float = density.CAP_M,
) -> dict[str, Any]:
    """Halo rows, the bbox scan's rows (before the family filter) and the
    index that serves ``location && halo`` — from ``EXPLAIN (ANALYZE,
    BUFFERS)`` of the halo query; its execution time."""
    sql = "EXPLAIN (ANALYZE, BUFFERS, TIMING OFF, FORMAT JSON) " + HALO_SQL.format(
        bbox=halo_bbox_sql(z, x, y, cap), floor=floor, family=f"'{family}'"
    )
    with conn.cursor() as cur:
        run(cur, "SET max_parallel_workers_per_gather = 0")
        plan = one(cur, sql)[0]
        rows = run(
            cur,
            HALO_SQL.format(
                bbox=halo_bbox_sql(z, x, y, cap), floor=floor, family=f"'{family}'"
            ),
        )

    nodes: list[dict[str, Any]] = []

    def walk(node: dict[str, Any]) -> None:
        nodes.append(node)
        for child in node.get("Plans", []):
            walk(child)

    walk(plan["Plan"])
    # the rows the bbox index returns = every visible place in the halo
    # bbox, before the family and floor filters
    scan = next(
        (
            n
            for n in nodes
            if n.get("Node Type") == "Bitmap Index Scan"
            and "location" in str(n.get("Index Cond", ""))
        ),
        None,
    )
    index_name = None
    for n in nodes:
        if n.get("Index Name") and "location" in n.get("Index Name", ""):
            index_name = n["Index Name"]
            break
    return {
        "halo_rows": len(rows),
        "bbox_scan_rows": scan.get("Actual Rows") if scan else None,
        "index": index_name,
        "exec_ms": plan["Execution Time"],
        "plan_head": _plan_text(plan["Plan"], 0, 6),
    }


def _plan_text(node: dict[str, Any], depth: int, limit: int) -> str:
    lines = [
        "  " * depth
        + node.get("Node Type", "?")
        + (f" rel={node['Relation Name']}" if node.get("Relation Name") else "")
    ]
    if "Index Name" in node:
        lines.append("  " * depth + "  index: " + node["Index Name"])
    if "Index Cond" in node:
        lines.append("  " * depth + "  cond: " + str(node["Index Cond"])[:90])
    if depth < limit:
        for child in node.get("Plans", []):
            lines.append(_plan_text(child, depth + 1, limit))
    return "\n".join(lines)


# ── the design's alternatives (standalone SQL over the same features) ──

FEATURES_SQL = """
WITH sampled AS MATERIALIZED (
  SELECT gp.id, gp.importance, gp.kind_id, ST_Transform(gp.location, 3857) AS p3857
  FROM geometries_geoplace gp
  WHERE gp.is_public = true AND gp.is_active = true
    AND gp.location && ST_Transform(ST_TileEnvelope({z},{x},{y}), 4326)
    AND EXISTS (SELECT 1 FROM geometries_geoplace_category gpc WHERE gpc.geo_place_id = gp.id)
    AND gp.id IN (
      SELECT gpc.geo_place_id FROM geometries_geoplace_category gpc
      JOIN categories_category cat ON gpc.category_id = cat.id
      LEFT JOIN categories_category parent ON cat.parent_id = parent.id
      LEFT JOIN categories_category grandparent ON parent.parent_id = grandparent.id
      WHERE cat.slug = ANY(ARRAY[{family}]::text[]) OR parent.slug = ANY(ARRAY[{family}]::text[])
         OR grandparent.slug = ANY(ARRAY[{family}]::text[])
    )
),
feats AS MATERIALIZED (
  SELECT sp.id, ST_X(sp.p3857) AS x, ST_Y(sp.p3857) AS y,
         cos(radians(ST_Y(ST_Transform(sp.p3857, 4326)))) AS coslat,
         (floor(ST_X(sp.p3857) / {cell})::bigint * 1000000
          + floor(ST_Y(sp.p3857) / {cell})::bigint) AS key
  FROM sampled sp
  JOIN (SELECT ranked.geo_place_id FROM (
          SELECT gpc.geo_place_id, ROW_NUMBER() OVER (PARTITION BY gpc.geo_place_id
            ORDER BY (gpc.category_id = sp.kind_id) DESC, cat."order", cat.id) AS rn
          FROM geometries_geoplace_category gpc JOIN categories_category cat ON gpc.category_id = cat.id
          JOIN sampled sp ON sp.id = gpc.geo_place_id) ranked WHERE rn = 1) pc ON pc.geo_place_id = sp.id
),
halo AS MATERIALIZED (
  {halo}
)
"""

CROSS_SQL = """ -- the cross product (design D's first measurement): every feature x every halo row
pairs AS (
  SELECT f.id, (h.x - f.x) * (h.x - f.x) + (h.y - f.y) * (h.y - f.y) AS d2
  FROM feats f JOIN halo h ON h.id <> f.id
    AND (h.x - f.x) * (h.x - f.x) + (h.y - f.y) * (h.y - f.y) <= ({cap} / f.coslat) * ({cap} / f.coslat)
),
ranked AS (SELECT id, d2, row_number() OVER (PARTITION BY id ORDER BY d2) AS rn FROM pairs)
SELECT f.id, COALESCE((SELECT LEAST(round(sqrt(r.d2) * f.coslat)::int, {cap}) FROM ranked r WHERE r.id = f.id AND r.rn = {k}), {cap}) AS isolation_m
FROM feats f ORDER BY f.id
"""

KNN_SQL = """ -- the per-feature index kNN (design D4 option C): ORDER BY geography(location) <-> feature LIMIT 20
SELECT f.id, iso.isolation_m FROM feats f
LEFT JOIN LATERAL (
  SELECT CASE WHEN count(*) >= {k} THEN LEAST(max(d)::int, {cap}) ELSE {cap} END AS isolation_m
  FROM (
    SELECT geography(gp.location) <-> geography(ST_Transform(ST_SetSRID(ST_MakePoint(f.x, f.y), 3857), 4326)) AS d
    FROM geometries_geoplace gp JOIN halo h ON h.id = gp.id
    WHERE gp.is_public = true AND gp.is_active = true AND gp.id <> f.id
      AND geography(gp.location) && _st_expand(geography(ST_Transform(ST_SetSRID(ST_MakePoint(f.x, f.y), 3857), 4326)), {cap}::float8)
    ORDER BY geography(gp.location) <-> geography(ST_Transform(ST_SetSRID(ST_MakePoint(f.x, f.y), 3857), 4326))
    LIMIT {k}
  ) k
) iso ON true ORDER BY f.id
"""

EARLY_OUT_SQL = """ -- the count-based early-out (design D4's "cheaper variant"): the grid stage
 -- with the dense radius at the smallest stop (250 m) — twenty colleagues inside it
 -- report 250 instead of the exact value; the rest is the exact whole-halo fallback
cells AS MATERIALIZED (
  SELECT h.id, h.x, h.y,
    (floor(h.x / {cell})::bigint + n.ox) * 1000000 + floor(h.y / {cell})::bigint + n.oy AS key
  FROM halo h CROSS JOIN (
    VALUES (-1, -1), (-1, 0), (-1, 1), (0, -1), (0, 0), (0, 1), (1, -1), (1, 0), (1, 1)
  ) AS n(ox, oy)
),
block AS MATERIALIZED (
  SELECT f.id, f.coslat,
    (h.x - f.x) * (h.x - f.x) + (h.y - f.y) * (h.y - f.y) AS d2
  FROM feats f JOIN cells h ON h.key = f.key AND h.id <> f.id
  WHERE (h.x - f.x) * (h.x - f.x) + (h.y - f.y) * (h.y - f.y) <= (250.0 / f.coslat) * (250.0 / f.coslat)
),
dense AS MATERIALIZED (
  SELECT id, 250 AS isolation_m FROM block GROUP BY id HAVING count(*) >= {k}
),
dense_ids AS MATERIALIZED (SELECT COALESCE(array_agg(id), '{{}}'::bigint[]) AS ids FROM dense),
sparse AS MATERIALIZED (
  SELECT f.* FROM feats f CROSS JOIN dense_ids d WHERE NOT (f.id = ANY(d.ids))
),
sparse_pairs AS MATERIALIZED (
  SELECT s.id, COALESCE(
    LEAST(round(sqrt((array_agg(
      (h.x - s.x) * (h.x - s.x) + (h.y - s.y) * (h.y - s.y)
      ORDER BY (h.x - s.x) * (h.x - s.x) + (h.y - s.y) * (h.y - s.y)
    ))[{k}]) * min(s.coslat))::int, {cap}), {cap}) AS isolation_m
  FROM sparse s
  LEFT JOIN halo h ON h.id <> s.id
    AND (h.x - s.x) * (h.x - s.x) + (h.y - s.y) * (h.y - s.y) <= ({cap} / s.coslat) * ({cap} / s.coslat)
  GROUP BY s.id
)
SELECT id, isolation_m FROM dense UNION ALL SELECT id, isolation_m FROM sparse_pairs
"""


def compare_variants(
    conn: Conn, z: int, x: int, y: int, family: str, floor: int, runs: int
) -> dict[str, Any]:
    halo = HALO_SQL.format(
        bbox=halo_bbox_sql(z, x, y, density.CAP_M), floor=floor, family=f"'{family}'"
    )
    env = f"ST_Transform(ST_TileEnvelope({z},{x},{y}), 4326)"
    latmax = f"GREATEST(abs(ST_YMin({env})), abs(ST_YMax({env})))"
    common = {
        "z": z,
        "x": x,
        "y": y,
        "family": f"'{family}'",
        "halo": halo,
        "cap": density.CAP_M,
        "k": density.K,
        "cell": f"(250.0 / cos(radians({latmax})))",
    }
    out: dict[str, Any] = {}
    for name, body in (
        ("cross", CROSS_SQL),
        ("knn", KNN_SQL),
        ("early-out", EARLY_OUT_SQL),
    ):
        sql = (
            FEATURES_SQL.format(
                z=z, x=x, y=y, family=f"'{family}'", halo=halo, cell=common["cell"]
            )
            .rstrip()
            .rstrip(",")
            + (",\n" if name != "knn" else "\n")
            + body.format(**common)
        )
        try:
            with conn.cursor() as cur:
                run(cur, "SET max_parallel_workers_per_gather = 0")
                values = {int(r[0]): int(r[1]) for r in run(cur, sql)}
                times = []
                for _ in range(max(3, runs // 4)):
                    t0 = time.perf_counter()
                    run(cur, sql)
                    times.append((time.perf_counter() - t0) * 1000)
            out[name] = {"values": values, "p50_ms": pct(times, 0.5)}
        except Exception as exc:
            conn.rollback()
            out[name] = {"error": str(exc).strip()[:200]}
    return out


# ── the guard sweep ───────────────────────────────────────────────────


def guard_sweep(families: tuple[str, ...], zooms: tuple[int, ...]) -> dict[str, Any]:
    """Every family on the 3x3 tiles around each centre at each zoom with
    the field and the family's floor: the WARNINGs of the pair budget."""
    warnings: list[str] = []
    checked = 0
    worst: list[tuple[int, str]] = []
    with fresh_connection() as conn:
        conn.add_notice_handler(
            lambda d: (
                warnings.append(d.message_primary or "")
                if str(getattr(d, "severity", "")).upper() == "WARNING"
                else None
            )
        )
        for centre, (lon, lat) in CENTRES.items():
            for z in zooms:
                cx, cy = tile_xy(lon, lat, z)
                for family in families:
                    floor = lib.POI_ISOLATION_FLOORS[family]
                    spec = lib.AMENITY_OVERLAYS[family]
                    # the seeded URLs' shape: the overlay's cluster params
                    url = {
                        "cluster_max_zoom": spec.cluster_max_zoom,
                        "importance_threshold": spec.graduation,
                    }
                    for dx in (-1, 0, 1):
                        for dy in (-1, 0, 1):
                            params = tile_params(family, floor, with_field=True, **url)
                            before = len(warnings)
                            fetch_tile(conn, z, cx + dx, cy + dy, params)
                            checked += 1
                            if len(warnings) > before:
                                worst.append(
                                    (
                                        z,
                                        f"{centre} {family} z{z} {cx + dx}/{cy + dy}: {warnings[-1]}",
                                    )
                                )
    return {"tiles": checked, "warnings": len(warnings), "worst": worst[:20]}


# ── main ──────────────────────────────────────────────────────────────


def percentile_table(name: str, without: list[float], with_: list[float]) -> str:
    inc = [w - o for w, o in zip(with_, without, strict=True)]
    return (
        f"  {name:28s} without p50 {pct(without, 0.5):7.0f} ms p95 {pct(without, 0.95):7.0f} | "
        f"with p50 {pct(with_, 0.5):7.0f} ms p95 {pct(with_, 0.95):7.0f} | "
        f"stage p50 {pct(inc, 0.5):6.0f} ms p95 {pct(inc, 0.95):6.0f} ms"
    )


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--tiles",
        default=",".join(DEFAULT_TILES),
        help="comma-separated tile names (see TILES)",
    )
    parser.add_argument("--runs", type=int, default=20)
    parser.add_argument(
        "--halo",
        action="store_true",
        help="halo rows and time at 0.5x / 1x / 2x the cap",
    )
    parser.add_argument(
        "--compare",
        action="store_true",
        help="the design's alternatives on the same tiles",
    )
    parser.add_argument(
        "--guard",
        action="store_true",
        help="count the stage's WARNINGs over the frames' tiles",
    )
    parser.add_argument("--json", help="write the results to this file")
    args = parser.parse_args()

    results: dict[str, Any] = {"runs": args.runs, "tiles": {}}
    print(
        f"isolation stage — cold tiles, {args.runs} runs per arm, fresh session per run (interleaved)"
    )
    print(
        f"constants: k={density.K} cap={density.CAP_M} m cell={density.ISOLATION_CELL_M} m budget={density.PAIR_BUDGET}"
    )
    if args.guard:
        sweep = guard_sweep(tuple(lib.POI_ISOLATION_FLOORS), (12, 13, 14, 15, 16))
        results["guard"] = sweep
        print(
            f"\nguard sweep: {sweep['tiles']} tiles (4 centres x z12-16 x 10 families x 3x3), {sweep['warnings']} WARNING(s) at budget {density.PAIR_BUDGET}"
        )
        for line in sweep["worst"]:
            print("  " + line[1])
    if not (args.guard and not args.tiles):
        with fresh_connection() as conn:
            for name in args.tiles.split(","):
                lon, lat, z, family, floor = TILES[name]
                x, y = tile_xy(lon, lat, z)
                extra: dict[str, Any] = {}
                if name.endswith("-transition"):
                    spec = lib.AMENITY_OVERLAYS[family]
                    extra = {
                        "cluster_max_zoom": spec.cluster_max_zoom,
                        "importance_threshold": spec.graduation,
                    }
                plain = tile_params(family, floor, with_field=False, **extra)
                opted = tile_params(family, floor, with_field=True, **extra)
                # warm-up
                fetch_tile(conn, z, x, y, plain)
                fetch_tile(conn, z, x, y, opted)
                without: list[float] = []
                with_: list[float] = []
                for _ in range(args.runs):
                    without.extend(cold_times((z, x, y), plain, 1))
                    with_.extend(cold_times((z, x, y), opted, 1))
                tile = fetch_tile(conn, z, x, y, opted)
                features = decode_mvt(tile)
                raw = [f for f in features if f.get("count") == 1]
                carrying = [f for f in raw if "isolation_m" in f]
                scan = halo_scan(conn, z, x, y, family, floor)
                values = sorted(int(f["isolation_m"]) for f in carrying)
                row = {
                    "z": z,
                    "x": x,
                    "y": y,
                    "family": family,
                    "floor": floor,
                    "features": len(features),
                    "raw_features": len(raw),
                    "carrying": len(carrying),
                    "halo_rows": scan["halo_rows"],
                    "bbox_scan_rows": scan["bbox_scan_rows"],
                    "halo_index": scan["index"],
                    "halo_ms": scan["exec_ms"],
                    "pairs": len(raw) * scan["halo_rows"],
                    "without_ms": without,
                    "with_ms": with_,
                    "isolation_q10_q50_q90": [
                        values[int(q * (len(values) - 1))] for q in (0.1, 0.5, 0.9)
                    ]
                    if values
                    else [],
                    "at_cap": sum(1 for v in values if v >= density.CAP_M),
                }
                print(f"\n== {name}: z{z} {x}/{y} {family} floor {floor}")
                print(
                    f"  features {row['features']} (raw {row['raw_features']}, carrying the property {row['carrying']}); "
                    f"halo rows {row['halo_rows']} (bbox scan reads {row['bbox_scan_rows']}, index {row['halo_index']}, {row['halo_ms']:.0f} ms); "
                    f"pairs {row['pairs']} ({'over' if row['pairs'] > density.PAIR_BUDGET else 'within'} the budget)"
                )
                print(
                    f"  isolation q10/q50/q90 {row['isolation_q10_q50_q90']}, at cap {row['at_cap']}"
                )
                print(percentile_table("", without, with_).strip())
                print("  halo plan:\n" + scan["plan_head"])
                if args.halo:
                    for cap in (density.CAP_M / 2, density.CAP_M, density.CAP_M * 2):
                        s = halo_scan(conn, z, x, y, family, floor, cap)
                        print(
                            f"  halo at cap {cap:5.0f} m: rows {s['halo_rows']:5d}  bbox scan {s['bbox_scan_rows']}  {s['exec_ms']:6.1f} ms"
                        )
                    row["halo_modes"] = {
                        str(int(cap)): halo_scan(conn, z, x, y, family, floor, cap)
                        for cap in (density.CAP_M / 2, density.CAP_M, density.CAP_M * 2)
                    }
                if args.compare:
                    variants = compare_variants(conn, z, x, y, family, floor, args.runs)
                    # the function's values are compared as a multiset (the
                    # standalone features are the tile's raw places, the
                    # function's are too — ids are not in the tile)
                    func_values = sorted(int(f["isolation_m"]) for f in carrying)
                    for vname, v in variants.items():
                        if "error" in v:
                            print(f"  variant {vname:10s}: ERROR {v['error']}")
                            continue
                        vals = sorted(int(x_) for x_ in v["values"].values())
                        mism = sum(
                            1 for a, b in zip(vals, func_values, strict=False) if a != b
                        ) + abs(len(vals) - len(func_values))
                        print(
                            f"  variant {vname:10s}: p50 {v['p50_ms']:7.0f} ms  values {len(vals)}  mismatches vs function {mism}"
                        )
                    row["variants"] = variants
                results["tiles"][name] = row
    if args.json:
        with open(args.json, "w") as fh:
            json.dump(results, fh, indent=1, default=str)
        print(f"\nresults → {args.json}")


if __name__ == "__main__":
    main()
