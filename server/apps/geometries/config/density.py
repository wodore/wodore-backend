"""Within-kind density rank: the isolation of a POI (openspec
``poi-density-rank``).

``importance`` is quantized per KIND — the kind's OSM range plus a handful
of tag bonuses, computed once at import — so it separates kinds but cannot
rank places WITHIN a kind (16,044 of 56,236 restaurants sit at exactly 60,
9,793 at exactly 45; 13 reach 65). The continuous quantity behind a
"density rank" is the ISOLATION of a place: the distance in metres to the
20th nearest place of its own family among that family's DRAWABLE places —
public and active places whose importance is at least the family's kind
FLOOR (the places that can ever be drawn: invisible places do not crowd,
30 information boards beside a museum do not make it a city museum) —
capped at 3,000 m. A village restaurant's 20th colleague is 3 km away; a
Bern old-town restaurant's is 333 m away.

The value is NOT stored: ``get_geoplaces_for_tiles`` computes it per tile
build (migration ``geometries.0079_tile_isolation_stage``) when a request
names the field in ``fields`` and carries the family's floor as the
``isolation_floor`` tile-URL parameter — the elevation rule of 0077, raw
features and the transition zone's graduated twin carry it, clusters never
do. This module is the one home of

* the constants of the FUNCTION BODY — k, the cap, the grid cell of the
  per-feature ranking, the pair budget of the workload guard — mirrored
  here for the Python port (:func:`isolation_values`), the benchmarks
  (``scripts/benchmark/poi_isolation_tiles.py``,
  ``poi_density_frames.py``) and the tests (a test pins the literals of
  the migration against this module);
* the KIND FLOORS per family — the last non-zero importance bar each
  family's presence settles on (the proposal's values; PR B of the change
  binds them): the basemaps seed reads them for the presence importance
  clauses and for the ``isolation_floor`` value each family's tile URL
  carries, so the set the stage MEASURES is exactly the set the presence
  admits (an overlay row may admit a lower importance through its own
  binding).

Distance definition (the function body's): the planar Web-Mercator (3857)
distance between the two places scaled by the cosine of the FEATURE's
latitude — within 0.3 % of the ellipsoidal distance, 1 m at 300 m —
rounded half to even, at most the cap.
"""

from __future__ import annotations

import math
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import numpy as np
    from numpy.typing import NDArray

#: The neighbour count k of the isolation ("the 20th nearest").
K: int = 20

#: The cap in metres — the maximum isolation value, the search radius of
#: the per-feature ranking and the width of the tile function's halo.
CAP_M: int = 3000

#: The cell size in true metres of the stage's grid: a feature is ranked
#: against the halo rows of its 3x3 block of cells, whose guaranteed
#: radius is one cell — every halo row within this distance of a feature
#: lies in its block, so the 20th nearest of the block IS the 20th nearest
#: overall (exact). Features with fewer than k rows inside the radius fall
#: back to the whole halo.
ISOLATION_CELL_M: int = 400

#: The stage's workload guard: emitted features x halo rows over this
#: budget skips the stage (the tile fails OPEN — built and cached without
#: the property, a WARNING names the tile). Calibrated by the tile
#: benchmark (``scripts/benchmark/poi_isolation_tiles.py``, September
#: snapshot): the design's provisional 1,000,000 was 92 % used by the
#: densest transition tile the seeded URLs request (Zürich z12 restaurants:
#: 418 graduated twins x 1,376 halo rows) and tripped by the same tile on
#: the raw path (1,023 features, +0.5 s with the grid stage) — production
#: carries more places than the snapshot, so a flip would have failed OPEN
#: on exactly the densest city tiles. The grid stage costs ≈ 0.35 µs per
#: pair: 4,000,000 caps the worst cold tile at ≈ +1.5 s (once per tile per
#: cache period) and still catches the pathological shapes (an unfiltered
#: request: every family, tens of millions of pairs).
PAIR_BUDGET: int = 4_000_000

#: The opt-in tile property and the tile-URL parameter that carries the
#: family's floor (the basemaps seed's one non-cluster ``tile_extra_params``
#: name).
ISOLATION_FIELD: str = "isolation_m"
ISOLATION_FLOOR_PARAM: str = "isolation_floor"

#: The range the tile function accepts for the floor (anything else and
#: the stage does not run).
ISOLATION_FLOOR_MIN: int = 0
ISOLATION_FLOOR_MAX: int = 100

#: The kind floor of each POI family: the last non-zero importance bar its
#: presence ladder settles on (proposal; ``seed_lib`` imports it for the
#: presence importance clauses and the ``isolation_floor`` value). Zero
#: means every visible place of the family counts (outdoor services have
#: no floor in their presence).
FAMILY_FLOORS: dict[str, int] = {
    "restaurant": 48,
    "health_and_emergency": 45,
    "outdoor_services": 0,
    "groceries": 45,
    "shopping": 45,
    "tourism": 50,
    "services": 45,
    "finance": 45,
    "utilities": 50,
    "automotive": 50,
}

#: The POI families this change measures, in the overlays' catalog order.
POI_FAMILIES: tuple[str, ...] = tuple(FAMILY_FLOORS)

#: The radius of the Web Mercator sphere (EPSG:3857): x = R * lon (rad),
#: y = R * ln(tan(pi/4 + lat/2)) — what PROJ computes for a point, to the
#: last bit; the Python port uses it to reproduce the function's 3857
#: coordinates without PROJ.
WEBMERCATOR_RADIUS_M: float = 6378137.0


def web_mercator(lon: float, lat: float) -> tuple[float, float]:
    """EPSG:3857 coordinates of a WGS84 point (the function's
    ``ST_Transform(location, 3857)``)."""
    x = WEBMERCATOR_RADIUS_M * math.radians(lon)
    y = WEBMERCATOR_RADIUS_M * math.log(math.tan(math.pi / 4 + math.radians(lat) / 2))
    return x, y


def isolation_value(d2_mercator_sorted: list[float], cos_lat: float) -> int:
    """The isolation of one feature from its candidates' squared Mercator
    distances sorted ascending (the port of the function's ``isolation``
    CTE): fewer than :data:`K` candidates → the cap; else the k-th
    smallest, as true metres (x cos² of the feature's latitude), rounded,
    at most the cap."""
    if len(d2_mercator_sorted) < K:
        return CAP_M
    metres = math.sqrt(d2_mercator_sorted[K - 1]) * cos_lat
    return min(round(metres), CAP_M)


def isolation_values(
    feature_x: NDArray[np.float64],
    feature_y: NDArray[np.float64],
    feature_cos_lat: NDArray[np.float64],
    halo_x: NDArray[np.float64],
    halo_y: NDArray[np.float64],
    feature_ids: NDArray[np.int64],
    halo_ids: NDArray[np.int64],
    *,
    chunk: int = 256,
) -> NDArray[np.int64]:
    """The isolation of every feature against the halo rows — the Python
    port of the tile function's stage, for the parity test and the frame
    script's ``--compare-tiles``.

    ``feature_*``: the emitted features' Web-Mercator coordinates and the
    cosine of their latitude; ``halo_*``: the family's drawable places
    around them (already filtered by the floor and the family); ``*_ids``
    distinguish a feature from itself in the halo. Returns one integer per
    feature. Same definition as the SQL: candidates inside the cap disc
    (Mercator distance x cos(feature latitude) <= cap), fewer than k → the
    cap, else the k-th nearest.
    """
    import numpy as np

    n = feature_x.shape[0]
    out = np.full(n, CAP_M, dtype=np.int64)
    if n == 0 or halo_x.shape[0] <= K:
        # no halo, or fewer than k OTHER rows can exist (a feature never
        # counts itself): every feature carries the cap
        return out
    for start in range(0, n, chunk):
        stop = min(start + chunk, n)
        dx = halo_x[None, :] - feature_x[start:stop, None]
        dy = halo_y[None, :] - feature_y[start:stop, None]
        d2 = dx * dx + dy * dy
        cos = feature_cos_lat[start:stop, None]
        cap2 = (CAP_M / cos) ** 2
        same = halo_ids[None, :] == feature_ids[start:stop, None]
        inside = (d2 <= cap2) & ~same
        d2 = np.where(inside, d2, np.inf)
        count = inside.sum(axis=1)
        # inf (fewer than k candidates) is clipped before the sqrt — the
        # count decides those rows below
        kth = np.minimum(np.partition(d2, K - 1, axis=1)[:, K - 1], cap2[:, 0])
        metres = np.sqrt(kth) * feature_cos_lat[start:stop]
        values = np.rint(metres).astype(np.int64)
        out[start:stop] = np.where(count >= K, np.minimum(values, CAP_M), CAP_M)
    return out
