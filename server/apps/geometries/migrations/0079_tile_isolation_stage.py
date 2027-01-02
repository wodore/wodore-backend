"""Isolation stage in ``get_geoplaces_for_tiles`` — the opt-in ``isolation_m``.

Openspec ``within-kind-density-rank`` (PR A, the mechanism; behaviour
neutral): the tile function computes, per tile build, every emitted raw
feature's distance to the 20th nearest DRAWABLE place of the request's own
family (the request's category filters, ``importance >= isolation_floor``)
within the 3 km cap — ``LEAST(d20, 3000)`` — and emits it as the feature
property ``isolation_m`` when, and only when, the request names the field
in ``fields`` AND carries an integer ``isolation_floor`` (0-100). The
``elevation`` rule of 0077: raw-path features and the clustered path's
graduated individuals carry it, cluster features never do (NULL is
omitted); every tile that does not qualify runs the 0078 statements
VERBATIM and stays byte-identical.

The stage (design D4, option D — no field, no command, always current):

* the HALO — the tile envelope expanded by the cap in Web-Mercator metres
  (``3000 / cos(highest |latitude| of the tile)``), one indexed bbox read
  of the place table, filtered by visibility, the floor and the request's
  category filters once (a MATERIALIZED CTE); the halo makes the value
  tile-invariant;
* per emitted feature the 20th nearest halo row inside the cap, in true
  metres (Mercator distance x cos(latitude of the feature)), rounded.

How the per-feature ranking avoids the full features x halo-rows cross
product of the design's first measurement (+0.69 s on the densest tile,
Zürich z14) and lands at ≈ +0.1 s there (benchmark:
``scripts/benchmark/poi_isolation_tiles.py``, September snapshot):

* a GRID, not a cross product: the halo rows are bucketed into cells of
  400 true metres and re-keyed under their own cell and the eight cells
  around it; a feature probes the hash ONCE and ranks only the rows of its
  3x3 block that lie inside the block's guaranteed radius (one cell — every
  halo row within 400 true metres of a feature is in its block, so the 20th
  nearest of those IS the 20th nearest overall; the grid is scaled by the
  HALO's highest latitude so the guarantee holds for every row whatever the
  feature's own cosine). Features with fewer than twenty colleagues inside
  that radius — the fringe, villages, sparse families — fall back to the
  whole halo inside the cap disc. Values are exact: 0 mismatches against
  the cross product on every benchmark tile and against the Python port on
  real data;
* no JOIN between CTEs: the planner estimates every materialized CTE at one
  row and planned those joins as nested loops that re-ran the sparse
  aggregate once per feature (539 x, +0.8 s). The dense ids travel as one
  array (``= ANY``), the values as one ``jsonb`` map looked up per feature,
  the ``max_features`` limit is a window rank; ``hcells`` and ``dense_ids``
  stay MATERIALIZED (an inlined ``hcells`` is nest-looped per feature);
* the family resolved ONCE: ``category_tree_array`` becomes a ``subtree``
  CTE of category ids and the halo probes each bbox row's associations by
  place (the same set as the verbatim ``IN``), not a hashed semi-join over
  the family's whole association table (60k rows for restaurants); the
  halo's Mercator coordinates are the sphere formulas PROJ evaluates.

Workload guard (spec "Stage budget"): ``emitted features x halo rows``
over the pair budget (4,000,000 — calibrated by the benchmark, see
``geometries.config.density.PAIR_BUDGET``) skips the stage inside the one
statement
(the count comes from the materialized CTEs — a timer cannot bound one
CTE of a statement), the tile is built and cached WITHOUT the property
and a ``WARNING`` names the tile — it fails OPEN: nothing is hidden.

Constants of the function body, mirrored in
``server/apps/geometries/config/density.py`` (the Python port, the
benchmarks and the tests read them): k = 20, cap 3,000 m, cell 400 m,
pair budget 4,000,000.

Deploy: the geoplaces ``?v=`` rotates through the explicit ``revision``
in ``basemaps.tile_assets`` (2 -> 3, step with this migration: a function
body does not move the data aggregates); the tile cache is purged before
and after the swap (the 0078 precedent). ``geoplaces_cluster_membership``
and ``geoplaces_cluster_grid_size`` are NOT re-created: the cluster-count
sync invariant of openspec ``geoplaces-near`` holds by construction.
"""

from __future__ import annotations

import importlib

from django.db import migrations

CACHE_PURGE_SQL = "DELETE FROM geometries_tile_cache;"

FUNCTION_SQL = r"""
CREATE OR REPLACE FUNCTION get_geoplaces_for_tiles(
  z integer,
  x integer,
  y integer,
  query_params jsonb DEFAULT '{}'::jsonb
)
RETURNS bytea AS $$
DECLARE
  mvt bytea;
  requested_language text;
  cluster_max_zoom int;
  cluster_low_zoom_offset int;
  importance_threshold int;
  cluster_radius_m float;
  cluster_ref_zoom int;
  max_features_limit int;
  max_label_zoom int;
  tile_bbox geometry;
  tile_bbox_4326 geometry;
  cache_key text;
  cached_tile bytea;
  cache_ttl_days INT;
  fields_array TEXT[];
  need_sources BOOLEAN;
  need_categories BOOLEAN;
  need_name BOOLEAN;
  need_elevation BOOLEAN;
  cache_version INT;
  is_clustered_zoom BOOLEAN;
  -- isolation stage (geometries.0079): opt-in, computed per tile build
  need_isolation BOOLEAN;
  isolation_floor INT;
  halo_bbox geometry;
  iso_cell DOUBLE PRECISION;
  iso_features INT;
  iso_halo_rows INT;
  categories_filter text;
  categories_all_filter text;
  category_tree_filter text;
  categories_array text[];
  categories_all_array text[];
  category_tree_array text[];
BEGIN
  -- The heavy clustered path (hundreds of thousands of rows at z<=6)
  -- picks parallel plans whose worker tuple queues spill through
  -- /dev/shm; small-shm containers (docker default 64 MB) OOM the tile
  -- with "could not resize shared memory segment". Serial execution
  -- spills to disk instead and is fast enough for a DB-cached tile —
  -- disable inner-query parallelism for this call only (transaction-
  -- local, nothing leaks to the connection).
  PERFORM set_config('max_parallel_workers_per_gather', '0', true);

  -- Extract parameters
  requested_language := COALESCE(NULLIF(query_params->>'lang', ''), 'de');
  cluster_max_zoom := COALESCE(NULLIF((query_params->>'cluster_max_zoom'), '')::int, 6);
  cluster_low_zoom_offset := COALESCE(NULLIF((query_params->>'cluster_low_zoom_offset'), '')::int, 2);
  importance_threshold := COALESCE(NULLIF((query_params->>'importance_threshold'), '')::int, 50);
  -- 5000 default: a NULL radius emptied every clustered tile in 0041
  -- (NULL grid_size comparisons) unless the client always sent it.
  cluster_radius_m := COALESCE(NULLIF((query_params->>'cluster_radius_m'), '')::float, 5000.0);
  cluster_ref_zoom := COALESCE(NULLIF((query_params->>'cluster_ref_zoom'), '')::int, 8);
  max_features_limit := (query_params->>'max_features')::int;
  max_label_zoom := COALESCE(NULLIF((query_params->>'max_label_zoom'), '')::int, 14);
  cache_ttl_days := COALESCE(NULLIF((query_params->>'cache_ttl_days'), '')::int, 7);
  cache_version := COALESCE(NULLIF((query_params->>'cache_version'), '')::int, 1);
  -- isolation_floor (0079): the family's kind floor — only places of at
  -- least this importance count as NEIGHBOURS of the isolation stage (the
  -- bindings decide who draws, the floor decides who counts). An integer
  -- 0-100, or nothing: any other value and the stage does not run — the
  -- tile is built exactly as if the field had not been named.
  isolation_floor := CASE
    WHEN (query_params->>'isolation_floor') ~ '^[0-9]{1,3}$'
      AND (query_params->>'isolation_floor')::int BETWEEN 0 AND 100
    THEN (query_params->>'isolation_floor')::int
    ELSE NULL
  END;

  -- Field gating by EXACT token (the 0041-era LIKE match let
  -- "categories_all" toggle "categories" and vice versa). Default
  -- fields carry the flat styling/filtering surface only — the
  -- "category" jsonb object and the "categories"/"sources" arrays
  -- are opt-in (they dominate tile size at city zooms).
  fields_array := COALESCE(
    string_to_array(NULLIF(query_params->>'fields', ''), ','),
    ARRAY['color', 'parent_color', 'parent_slug', 'importance', 'count', 'name', 'slug']
  );
  need_categories := 'categories' = ANY(fields_array);
  need_sources := 'sources' = ANY(fields_array);
  need_name := 'name' = ANY(fields_array);

  IF z < max_label_zoom THEN
    need_name := FALSE;
  END IF;
  need_elevation := 'elevation' = ANY(fields_array);
  -- The isolation stage runs ONLY when the request names the property
  -- AND carries the floor (the elevation rule). Every other tile is
  -- byte-identical to a pre-0079 tile: the two statements it runs are
  -- the 0078 ones verbatim.
  need_isolation := 'isolation_m' = ANY(fields_array) AND isolation_floor IS NOT NULL;

  -- Category filters: exact-slug OR, exact-slug AND, and subtree OR
  -- (slug matched against a linked category's kind, group or domain).
  -- Comma-separated strings (URL-friendly); the 0028-era ``::text[]"
  -- cast required Postgres array literals (``{a,b}``) and rejected
  -- plain ``a,b`` values.
  categories_filter := query_params->>'categories';
  categories_all_filter := query_params->>'categories_all';
  category_tree_filter := query_params->>'category_tree';
  categories_array := string_to_array(NULLIF(categories_filter, ''), ',');
  categories_all_array := string_to_array(NULLIF(categories_all_filter, ''), ',');
  category_tree_array := string_to_array(NULLIF(category_tree_filter, ''), ',');
  IF categories_array = ARRAY[]::text[] THEN
    categories_array := NULL;
  END IF;
  IF categories_all_array = ARRAY[]::text[] THEN
    categories_all_array := NULL;
  END IF;
  IF category_tree_array = ARRAY[]::text[] THEN
    category_tree_array := NULL;
  END IF;

  -- Clustering active at this zoom level (full zone OR transition zone)
  is_clustered_zoom := (cluster_max_zoom IS NOT NULL AND z <= cluster_max_zoom + cluster_low_zoom_offset);

  -- Cache lookup
  cache_key := md5(query_params::text || cache_version::text);

  SELECT tile_data INTO cached_tile
  FROM geometries_tile_cache cache
  WHERE cache.z = get_geoplaces_for_tiles.z
    AND cache.x = get_geoplaces_for_tiles.x
    AND cache.y = get_geoplaces_for_tiles.y
    AND cache.params_hash = cache_key
    AND cache.expires_at > NOW();

  IF cached_tile IS NOT NULL THEN
    RETURN cached_tile;
  END IF;

  -- Compute tile bounds
  tile_bbox := ST_TileEnvelope(z, x, y);
  tile_bbox_4326 := ST_Transform(tile_bbox, 4326);

  IF need_isolation THEN
    -- The HALO: the tile envelope expanded by the cap (3,000 m) on every
    -- side, in Web-Mercator metres 3000 / cos(highest |latitude| of the
    -- tile) — the Mercator scale grows with latitude, so the tile's
    -- highest |lat| is the widest expansion the tile needs and the halo
    -- is never shorter than the cap anywhere in it (it over-covers
    -- slightly toward the equator, which costs nothing). Every place
    -- within the cap of every feature of the tile lies inside, so the
    -- 20th nearest colleague is found from EVERY tile that draws a
    -- place — the value is tile-invariant (a corner test pins it).
    halo_bbox := ST_Envelope(
      ST_Transform(
        ST_Expand(
          tile_bbox,
          3000.0 / cos(radians(GREATEST(abs(ST_YMin(tile_bbox_4326)), abs(ST_YMax(tile_bbox_4326))))),
          3000.0 / cos(radians(GREATEST(abs(ST_YMin(tile_bbox_4326)), abs(ST_YMax(tile_bbox_4326)))))
        ),
        4326
      )
    );
    -- The stage's GRID: cells of 400 TRUE metres, and a feature is ranked
    -- only against the halo rows of its 3x3 block of cells — the
    -- guaranteed radius of that block is one cell (400 m): every row
    -- within 400 true metres of the feature sits in the block. The grid
    -- is scaled by the HALO's own highest |latitude|, which makes that
    -- guarantee exact for every halo row whatever the feature's own
    -- cosine (a row's Web-Mercator offset per true metre is largest at
    -- the halo's top). Features with fewer than twenty rows inside that
    -- radius fall back to the whole halo (the sparse branch).
    iso_cell := 400.0 / cos(radians(GREATEST(abs(ST_YMin(halo_bbox)), abs(ST_YMax(halo_bbox)))));
  END IF;

  IF is_clustered_zoom THEN
    IF need_isolation THEN
    -- CLUSTERED PATH: membership via the SHARED helper
    -- SYNC: geoplaces_cluster_membership (this migration) is the
    -- single source of truth for grid size (geoplaces_cluster_grid_
    -- size), cell snapping, the hybrid importance split and the
    -- visibility/category filters. The /v1/geoplaces/near endpoint
    -- queries the same helper — cluster member lists and tile cluster
    -- counts cannot drift apart. Change membership logic THERE,
    -- never here.
    WITH
    membership AS MATERIALIZED (
      SELECT * FROM geoplaces_cluster_membership(z, tile_bbox_4326, query_params)
    ),

    subtree AS MATERIALIZED (
      -- the category ids of the request's category_tree families (the
      -- kind / group / domain slug match of sampled_pois, resolved ONCE:
      -- the halo then probes each bbox row's associations by place — the
      -- planner sizes a hashed semi-join over the family's whole
      -- association table (60k rows for restaurants) from a one-row
      -- estimate and picks it; -10 to -25 ms per halo on real data)
      SELECT cat.id
      FROM categories_category cat
      LEFT JOIN categories_category parent ON cat.parent_id = parent.id
      LEFT JOIN categories_category grandparent ON parent.parent_id = grandparent.id
      WHERE category_tree_array IS NULL
        OR cat.slug = ANY(category_tree_array)
        OR parent.slug = ANY(category_tree_array)
        OR grandparent.slug = ANY(category_tree_array)
    ),

    halo AS MATERIALIZED (
      -- the tile's halo: visible places of at least the floor inside the
      -- halo bbox, passing the request's OWN category filters (the
      -- sampled_pois semantics), one indexed bbox read
      SELECT gp.id, gp.location
      FROM geometries_geoplace gp
      WHERE gp.is_public = true
        AND gp.is_active = true
        AND gp.location && halo_bbox
        AND gp.importance >= isolation_floor
        AND EXISTS (
          SELECT 1 FROM geometries_geoplace_category gpc
          WHERE gpc.geo_place_id = gp.id
        )
        AND (
          categories_array IS NULL
          OR gp.id IN (
            SELECT gpc.geo_place_id
            FROM geometries_geoplace_category gpc
            JOIN categories_category cat ON gpc.category_id = cat.id
            WHERE cat.slug = ANY(categories_array)
          )
        )
        AND (
          categories_all_array IS NULL
          OR gp.id IN (
            SELECT gpc.geo_place_id
            FROM geometries_geoplace_category gpc
            JOIN categories_category cat ON gpc.category_id = cat.id
            WHERE cat.slug = ANY(categories_all_array)
            GROUP BY gpc.geo_place_id
            HAVING COUNT(DISTINCT cat.slug) = array_length(categories_all_array, 1)
          )
        )
        AND (
          category_tree_array IS NULL
          OR EXISTS (
            SELECT 1 FROM geometries_geoplace_category gpc
            WHERE gpc.geo_place_id = gp.id
              AND gpc.category_id IN (SELECT id FROM subtree)
          )
        )
    ),

    halo_pts AS MATERIALIZED (
      -- the halo's Web-Mercator coordinates, once per row: the sphere
      -- formulas PROJ evaluates for EPSG:3857 (x = R * lon, y = R *
      -- ln(tan(pi/4 + lat/2))), ~1 µs instead of a transform per row
      SELECT
        h.id,
        6378137.0 * radians(ST_X(h.location)) AS x,
        6378137.0 * ln(tan(pi() / 4 + radians(ST_Y(h.location)) / 2)) AS y
      FROM halo h
    ),

    feats AS MATERIALIZED (
      -- every emitted feature that will carry the property, with its
      -- Web-Mercator coordinates, its own cosine (true metres =
      -- Mercator metres x cos(latitude of the feature)) and its cell
      -- key; b2 = the guaranteed radius squared, in Mercator units
      SELECT
        t.id,
        ST_X(t.location_3857) AS x,
        ST_Y(t.location_3857) AS y,
        t.coslat,
        (400.0 / t.coslat) * (400.0 / t.coslat) AS b2,
        (floor(ST_X(t.location_3857) / iso_cell)::bigint * 1000000
          + floor(ST_Y(t.location_3857) / iso_cell)::bigint) AS key
      FROM (
        -- the cosine once per twin (one back-transform, not three)
        SELECT
          m.id,
          m.location_3857,
          cos(radians(ST_Y(ST_Transform(m.location_3857, 4326)))) AS coslat
        FROM membership m
        WHERE NOT m.is_clustered
      ) t
    ),

    guard AS MATERIALIZED (
      -- the stage's workload: emitted features x halo rows. Over the
      -- pair budget (4,000,000) the stage is skipped: fcells is empty,
      -- nothing is ranked, no property is emitted and the tile fails OPEN
      -- (every place reads as isolated); the WARNING follows the statement.
      SELECT (SELECT count(*) FROM feats) * (SELECT count(*) FROM halo) AS pairs
    ),

    fcells AS MATERIALIZED (
      SELECT * FROM feats WHERE (SELECT pairs FROM guard) <= 4000000
    ),

    hcells AS MATERIALIZED (
      -- every halo row under the key of its OWN cell and of the eight
      -- cells around it: one hash probe per feature returns exactly
      -- the rows of its 3x3 block (MATERIALIZED: the planner hashes a
      -- CTE it can size — an inlined one it would nest-loop per feature)
      SELECT
        p.id,
        p.x,
        p.y,
        (floor(p.x / iso_cell)::bigint + n.ox) * 1000000
          + floor(p.y / iso_cell)::bigint + n.oy AS key
      FROM halo_pts p
      CROSS JOIN (
        VALUES (-1, -1), (-1, 0), (-1, 1), (0, -1), (0, 0), (0, 1), (1, -1), (1, 0), (1, 1)
      ) AS n(ox, oy)
    ),

    block_rows AS (
      -- candidates inside the guaranteed radius (one cell), in Mercator
      -- units — the feature's cosine is applied to the 20th only
      SELECT
        f.id,
        f.coslat,
        (h.x - f.x) * (h.x - f.x) + (h.y - f.y) * (h.y - f.y) AS d2
      FROM fcells f
      JOIN hcells h ON h.key = f.key AND h.id <> f.id
      WHERE (h.x - f.x) * (h.x - f.x) + (h.y - f.y) * (h.y - f.y) <= f.b2
    ),

    dense AS MATERIALIZED (
      -- twenty or more colleagues inside the radius: the 20th nearest of
      -- them IS the 20th nearest overall (every closer row lies inside
      -- the block too). The value directly — no join back to the feature.
      SELECT
        id,
        LEAST(round(sqrt((array_agg(d2 ORDER BY d2))[20]) * min(coslat))::int, 3000) AS isolation_m
      FROM block_rows
      GROUP BY id
      HAVING count(*) >= 20
    ),

    dense_ids AS MATERIALIZED (
      -- ONE row: the dense features' ids as an array. The planner
      -- estimates every CTE at one row and would nest-loop a join
      -- between two CTEs (rescanning, recomputing); an array membership
      -- test needs no estimate (Zürich z14: 539 x 531 rows, ~0 ms).
      SELECT COALESCE(array_agg(id), '{}'::bigint[]) AS ids FROM dense
    ),

    sparse AS (
      SELECT f.*
      FROM fcells f
      CROSS JOIN dense_ids d
      WHERE NOT (f.id = ANY(d.ids))
    ),

    sparse_pairs AS (
      -- the rest: ranked against the whole halo inside the cap disc;
      -- fewer than twenty inside the cap -> the cap
      SELECT
        s.id,
        COALESCE(
          LEAST(round(sqrt((array_agg(
            (h.x - s.x) * (h.x - s.x) + (h.y - s.y) * (h.y - s.y)
            ORDER BY (h.x - s.x) * (h.x - s.x) + (h.y - s.y) * (h.y - s.y)
          ))[20]) * min(s.coslat))::int, 3000),
          3000
        ) AS isolation_m
      FROM sparse s
      LEFT JOIN halo_pts h
        ON h.id <> s.id
        AND (h.x - s.x) * (h.x - s.x) + (h.y - s.y) * (h.y - s.y)
          <= (3000.0 / s.coslat) * (3000.0 / s.coslat)
      GROUP BY s.id
    ),

    isolation AS MATERIALIZED (
      -- ONE row: id -> value as a jsonb object, looked up per feature
      -- (a join between CTEs would be planned on one-row estimates)
      SELECT COALESCE(
        jsonb_object_agg(id::text, isolation_m), '{}'::jsonb
      ) AS m
      FROM (
        SELECT id, isolation_m FROM dense
        UNION ALL
        SELECT id, isolation_m FROM sparse_pairs
      ) ranked
    ),

    clustered_features AS (
      SELECT
        ST_AsMVTGeom(
          (array_agg(location_3857 ORDER BY importance DESC))[1],
          tile_bbox, 4096, 64, true
        ) AS geom,
        (array_agg(color ORDER BY importance DESC))[1] AS color,
        (array_agg(parent_color ORDER BY importance DESC))[1] AS parent_color,
        (array_agg(parent_slug ORDER BY importance DESC))[1] AS parent_slug,
        (array_agg(category_slug ORDER BY importance DESC))[1] AS category_slug,
        (array_agg(category_identifier ORDER BY importance DESC))[1] AS category_identifier,
        (array_agg(category_order ORDER BY importance DESC))[1] AS category_order,
        NULL::jsonb AS categories,
        NULL::jsonb AS sources,
        (array_agg(importance ORDER BY importance DESC))[1] AS importance,
        COUNT(*)::int AS count,
        ''::text AS name,
        ''::text AS slug,
        NULL::int AS elevation,
        -- opt-in properties are never on cluster features (the elevation
        -- rule of 0077) — the isolation of 0079 included
        NULL::int AS isolation_m,
        -- Cell identity for the near endpoint: MVT quantization of the
        -- anchor (~±10 m at z9) can cross a 50 m floor cell boundary,
        -- so anchor-snapping alone cannot reproduce membership exactly.
        -- The cell ids ARE the grouping keys — a client that pins
        -- cell_x/cell_y gets the exact member set by construction.
        -- Cast to int: the helper's ROUND() yields float8, which MVT
        -- would encode as a 64-bit double (wire type 1) — ints encode
        -- as varints like every other property.
        cell_x::int AS cell_x,
        cell_y::int AS cell_y

      FROM membership

      -- is_clustered (helper column) == the 0076 condition
      -- (z <= cluster_max_zoom OR importance < importance_threshold)
      -- AND grid_size >= 50
      WHERE is_clustered

      GROUP BY
        category_identifier,
        cell_x,
        cell_y
    ),

    raw_features AS (
      SELECT
        ST_AsMVTGeom(location_3857, tile_bbox, 4096, 64, true) AS geom,
        color,
        parent_color,
        parent_slug,
        category_slug,
        category_identifier,
        category_order,
        NULL::jsonb AS categories,
        NULL::jsonb AS sources,
        importance,
        1 AS count,
        -- Real identity for graduated individuals (empty since 0076:
        -- the twin hardcoded '' name/slug, leaving hybrid-band markers
        -- without slug for promoteId/selection or popup lookups; the
        -- name still respects the max_label_zoom gate).
        CASE WHEN need_name THEN resolved_name ELSE ''::text END AS name,
        slug,
        CASE WHEN need_elevation THEN elevation ELSE NULL::int END AS elevation,
        -- the isolation stage's property (0079): every graduated
        -- individual carries it, no cluster feature does
        (iso.m ->> m.id::text)::int AS isolation_m,
        NULL::int AS cell_x,
        NULL::int AS cell_y

      FROM membership m
      CROSS JOIN isolation iso

      -- NOT is_clustered == the 0076 twin condition
      -- z > cluster_max_zoom AND (importance >= importance_threshold
      -- OR grid_size < 50): raw features only in the transition zone
      -- for high-importance POIs; full clustering zone has NO raw
      -- features at all.
      WHERE NOT m.is_clustered

      ORDER BY importance DESC
    )

    SELECT INTO mvt, iso_features, iso_halo_rows
      ST_AsMVT(mvt.*, 'geoplaces', 4096, 'geom'),
      (SELECT count(*) FROM feats),
      (SELECT count(*) FROM halo)
    FROM (
      SELECT * FROM (
        SELECT * FROM clustered_features
        UNION ALL
        SELECT * FROM raw_features
      ) all_features
      WHERE geom IS NOT NULL
    ) mvt;
    ELSE
      -- CLUSTERED PATH: membership via the SHARED helper
      -- SYNC: geoplaces_cluster_membership (this migration) is the
      -- single source of truth for grid size (geoplaces_cluster_grid_
      -- size), cell snapping, the hybrid importance split and the
      -- visibility/category filters. The /v1/geoplaces/near endpoint
      -- queries the same helper — cluster member lists and tile cluster
      -- counts cannot drift apart. Change membership logic THERE,
      -- never here.
      WITH
      membership AS MATERIALIZED (
        SELECT * FROM geoplaces_cluster_membership(z, tile_bbox_4326, query_params)
      ),

      clustered_features AS (
        SELECT
          ST_AsMVTGeom(
            (array_agg(location_3857 ORDER BY importance DESC))[1],
            tile_bbox, 4096, 64, true
          ) AS geom,
          (array_agg(color ORDER BY importance DESC))[1] AS color,
          (array_agg(parent_color ORDER BY importance DESC))[1] AS parent_color,
          (array_agg(parent_slug ORDER BY importance DESC))[1] AS parent_slug,
          (array_agg(category_slug ORDER BY importance DESC))[1] AS category_slug,
          (array_agg(category_identifier ORDER BY importance DESC))[1] AS category_identifier,
          (array_agg(category_order ORDER BY importance DESC))[1] AS category_order,
          NULL::jsonb AS categories,
          NULL::jsonb AS sources,
          (array_agg(importance ORDER BY importance DESC))[1] AS importance,
          COUNT(*)::int AS count,
          ''::text AS name,
          ''::text AS slug,
          NULL::int AS elevation,
          -- Cell identity for the near endpoint: MVT quantization of the
          -- anchor (~±10 m at z9) can cross a 50 m floor cell boundary,
          -- so anchor-snapping alone cannot reproduce membership exactly.
          -- The cell ids ARE the grouping keys — a client that pins
          -- cell_x/cell_y gets the exact member set by construction.
          -- Cast to int: the helper's ROUND() yields float8, which MVT
          -- would encode as a 64-bit double (wire type 1) — ints encode
          -- as varints like every other property.
          cell_x::int AS cell_x,
          cell_y::int AS cell_y

        FROM membership

        -- is_clustered (helper column) == the 0076 condition
        -- (z <= cluster_max_zoom OR importance < importance_threshold)
        -- AND grid_size >= 50
        WHERE is_clustered

        GROUP BY
          category_identifier,
          cell_x,
          cell_y
      ),

      raw_features AS (
        SELECT
          ST_AsMVTGeom(location_3857, tile_bbox, 4096, 64, true) AS geom,
          color,
          parent_color,
          parent_slug,
          category_slug,
          category_identifier,
          category_order,
          NULL::jsonb AS categories,
          NULL::jsonb AS sources,
          importance,
          1 AS count,
          -- Real identity for graduated individuals (empty since 0076:
          -- the twin hardcoded '' name/slug, leaving hybrid-band markers
          -- without slug for promoteId/selection or popup lookups; the
          -- name still respects the max_label_zoom gate).
          CASE WHEN need_name THEN resolved_name ELSE ''::text END AS name,
          slug,
          CASE WHEN need_elevation THEN elevation ELSE NULL::int END AS elevation,
          NULL::int AS cell_x,
          NULL::int AS cell_y

        FROM membership

        -- NOT is_clustered == the 0076 twin condition
        -- z > cluster_max_zoom AND (importance >= importance_threshold
        -- OR grid_size < 50): raw features only in the transition zone
        -- for high-importance POIs; full clustering zone has NO raw
        -- features at all.
        WHERE NOT is_clustered

        ORDER BY importance DESC
      )

      SELECT INTO mvt ST_AsMVT(mvt.*, 'geoplaces', 4096, 'geom') FROM (
        SELECT * FROM (
          SELECT * FROM clustered_features
          UNION ALL
          SELECT * FROM raw_features
        ) all_features
        WHERE geom IS NOT NULL
      ) mvt;
    END IF;
  ELSIF need_isolation THEN
    -- RAW PATH: full fields with categories/sources aggregation
    WITH
    sampled_pois AS MATERIALIZED (
      SELECT
        gp.id,
        gp.slug,
        gp.importance,
        gp.elevation,
        gp.i18n,
        gp.name,
        -- the ANCHOR category — primary_cat ranks by it (SYNC with
        -- geoplaces_cluster_membership: the two must agree)
        gp.kind_id,
        ST_Transform(gp.location, 3857) AS location_3857,
        -- the isolation stage's per-feature cosine reads the 4326 point
        gp.location AS location_4326
      FROM geometries_geoplace gp
      WHERE gp.is_public = true
        AND gp.is_active = true
        AND gp.location && tile_bbox_4326
        AND EXISTS (
          SELECT 1 FROM geometries_geoplace_category gpc
          WHERE gpc.geo_place_id = gp.id
        )
        AND (
          categories_array IS NULL
          OR gp.id IN (
            SELECT gpc.geo_place_id
            FROM geometries_geoplace_category gpc
            JOIN categories_category cat ON gpc.category_id = cat.id
            WHERE cat.slug = ANY(categories_array)
          )
        )
        AND (
          categories_all_array IS NULL
          OR gp.id IN (
            SELECT gpc.geo_place_id
            FROM geometries_geoplace_category gpc
            JOIN categories_category cat ON gpc.category_id = cat.id
            WHERE cat.slug = ANY(categories_all_array)
            GROUP BY gpc.geo_place_id
            HAVING COUNT(DISTINCT cat.slug) = array_length(categories_all_array, 1)
          )
        )
        AND (
          category_tree_array IS NULL
          OR gp.id IN (
            SELECT gpc.geo_place_id
            FROM geometries_geoplace_category gpc
            JOIN categories_category cat ON gpc.category_id = cat.id
            LEFT JOIN categories_category parent ON cat.parent_id = parent.id
            LEFT JOIN categories_category grandparent ON parent.parent_id = grandparent.id
            WHERE cat.slug = ANY(category_tree_array)
              OR parent.slug = ANY(category_tree_array)
              OR grandparent.slug = ANY(category_tree_array)
          )
        )
    ),

    primary_cat AS (
      SELECT
        ranked.geo_place_id,
        cat.slug AS category_slug,
        cat.identifier AS category_identifier,
        cat."order" AS category_order,
        cat.color AS color,
        parent.slug AS parent_slug,
        parent.color AS parent_color
      FROM (
        SELECT
          gpc.geo_place_id,
          gpc.category_id,
          ROW_NUMBER() OVER (
            PARTITION BY gpc.geo_place_id
            ORDER BY (gpc.category_id = sp.kind_id) DESC, cat."order", cat.id
          ) AS rn
        FROM geometries_geoplace_category gpc
        JOIN categories_category cat ON gpc.category_id = cat.id
        JOIN sampled_pois sp ON sp.id = gpc.geo_place_id
      ) ranked
      JOIN categories_category cat ON ranked.category_id = cat.id
      LEFT JOIN categories_category parent ON cat.parent_id = parent.id
      WHERE ranked.rn = 1
    ),

    poi_categories AS (
      SELECT
        gpc.geo_place_id,
        jsonb_agg(
          jsonb_build_object(
            'slug', cat.slug,
            'identifier', cat.identifier,
            'name', cat.name,
            'color', cat.color
          ) ORDER BY cat."order"
        ) AS categories
      FROM geometries_geoplace_category gpc
      JOIN sampled_pois sp ON sp.id = gpc.geo_place_id
      JOIN categories_category cat ON gpc.category_id = cat.id
      GROUP BY gpc.geo_place_id
    ),

    poi_sources AS (
      SELECT
        gsa.geo_place_id,
        jsonb_agg(
          jsonb_build_object(
            'slug', o.slug,
            'source_id', gsa.source_id
          )
        ) AS sources
      FROM geometries_geoplacesourceassociation gsa
      JOIN sampled_pois sp ON sp.id = gsa.geo_place_id
      JOIN organizations_organization o ON gsa.organization_id = o.id
      WHERE o.slug IS NOT NULL
      GROUP BY gsa.geo_place_id
    ),

    places AS (
      SELECT
        sp.id,
        sp.slug,
        sp.location_3857,
        sp.location_4326,
        sp.importance,
        sp.elevation,
        sp.i18n,
        sp.name,
        pc.category_slug,
        pc.category_identifier,
        pc.category_order,
        pc.color,
        pc.parent_slug,
        pc.parent_color
      FROM sampled_pois sp
      JOIN primary_cat pc ON pc.geo_place_id = sp.id
    ),

    -- the features that will be emitted: the max_features limit is
    -- applied as a rank over places, before the stage — the property is
    -- computed for exactly the emitted features (id tie-break: a
    -- deterministic tile)
    -- the features that will be emitted: the max_features limit is a
    -- window rank over ``places`` (no join back — the planner estimates
    -- every CTE at one row and would rescan it per place)
    ranked_places AS MATERIALIZED (
      SELECT
        places.*,
        row_number() OVER (ORDER BY importance DESC, places.id) AS rn
      FROM places
    ),

    subtree AS MATERIALIZED (
      -- the category ids of the request's category_tree families (the
      -- kind / group / domain slug match of sampled_pois, resolved ONCE:
      -- the halo then probes each bbox row's associations by place — the
      -- planner sizes a hashed semi-join over the family's whole
      -- association table (60k rows for restaurants) from a one-row
      -- estimate and picks it; -10 to -25 ms per halo on real data)
      SELECT cat.id
      FROM categories_category cat
      LEFT JOIN categories_category parent ON cat.parent_id = parent.id
      LEFT JOIN categories_category grandparent ON parent.parent_id = grandparent.id
      WHERE category_tree_array IS NULL
        OR cat.slug = ANY(category_tree_array)
        OR parent.slug = ANY(category_tree_array)
        OR grandparent.slug = ANY(category_tree_array)
    ),

    halo AS MATERIALIZED (
      -- the tile's halo: visible places of at least the floor inside the
      -- halo bbox, passing the request's OWN category filters (the
      -- sampled_pois semantics), one indexed bbox read
      SELECT gp.id, gp.location
      FROM geometries_geoplace gp
      WHERE gp.is_public = true
        AND gp.is_active = true
        AND gp.location && halo_bbox
        AND gp.importance >= isolation_floor
        AND EXISTS (
          SELECT 1 FROM geometries_geoplace_category gpc
          WHERE gpc.geo_place_id = gp.id
        )
        AND (
          categories_array IS NULL
          OR gp.id IN (
            SELECT gpc.geo_place_id
            FROM geometries_geoplace_category gpc
            JOIN categories_category cat ON gpc.category_id = cat.id
            WHERE cat.slug = ANY(categories_array)
          )
        )
        AND (
          categories_all_array IS NULL
          OR gp.id IN (
            SELECT gpc.geo_place_id
            FROM geometries_geoplace_category gpc
            JOIN categories_category cat ON gpc.category_id = cat.id
            WHERE cat.slug = ANY(categories_all_array)
            GROUP BY gpc.geo_place_id
            HAVING COUNT(DISTINCT cat.slug) = array_length(categories_all_array, 1)
          )
        )
        AND (
          category_tree_array IS NULL
          OR EXISTS (
            SELECT 1 FROM geometries_geoplace_category gpc
            WHERE gpc.geo_place_id = gp.id
              AND gpc.category_id IN (SELECT id FROM subtree)
          )
        )
    ),

    halo_pts AS MATERIALIZED (
      -- the halo's Web-Mercator coordinates, once per row: the sphere
      -- formulas PROJ evaluates for EPSG:3857 (x = R * lon, y = R *
      -- ln(tan(pi/4 + lat/2))), ~1 µs instead of a transform per row
      SELECT
        h.id,
        6378137.0 * radians(ST_X(h.location)) AS x,
        6378137.0 * ln(tan(pi() / 4 + radians(ST_Y(h.location)) / 2)) AS y
      FROM halo h
    ),

    feats AS MATERIALIZED (
      -- every emitted feature that will carry the property, with its
      -- Web-Mercator coordinates, its own cosine (true metres =
      -- Mercator metres x cos(latitude of the feature)) and its cell
      -- key; b2 = the guaranteed radius squared, in Mercator units
      SELECT
        p.id,
        ST_X(p.location_3857) AS x,
        ST_Y(p.location_3857) AS y,
        cos(radians(ST_Y(p.location_4326))) AS coslat,
        (400.0 / cos(radians(ST_Y(p.location_4326))))
          * (400.0 / cos(radians(ST_Y(p.location_4326)))) AS b2,
        (floor(ST_X(p.location_3857) / iso_cell)::bigint * 1000000
          + floor(ST_Y(p.location_3857) / iso_cell)::bigint) AS key
      FROM ranked_places p
      WHERE p.rn <= COALESCE(max_features_limit, 2147483647::bigint)
    ),

    guard AS MATERIALIZED (
      -- the stage's workload: emitted features x halo rows. Over the
      -- pair budget (4,000,000) the stage is skipped: fcells is empty,
      -- nothing is ranked, no property is emitted and the tile fails OPEN
      -- (every place reads as isolated); the WARNING follows the statement.
      SELECT (SELECT count(*) FROM feats) * (SELECT count(*) FROM halo) AS pairs
    ),

    fcells AS MATERIALIZED (
      SELECT * FROM feats WHERE (SELECT pairs FROM guard) <= 4000000
    ),

    hcells AS MATERIALIZED (
      -- every halo row under the key of its OWN cell and of the eight
      -- cells around it: one hash probe per feature returns exactly
      -- the rows of its 3x3 block (MATERIALIZED: the planner hashes a
      -- CTE it can size — an inlined one it would nest-loop per feature)
      SELECT
        p.id,
        p.x,
        p.y,
        (floor(p.x / iso_cell)::bigint + n.ox) * 1000000
          + floor(p.y / iso_cell)::bigint + n.oy AS key
      FROM halo_pts p
      CROSS JOIN (
        VALUES (-1, -1), (-1, 0), (-1, 1), (0, -1), (0, 0), (0, 1), (1, -1), (1, 0), (1, 1)
      ) AS n(ox, oy)
    ),

    block_rows AS (
      -- candidates inside the guaranteed radius (one cell), in Mercator
      -- units — the feature's cosine is applied to the 20th only
      SELECT
        f.id,
        f.coslat,
        (h.x - f.x) * (h.x - f.x) + (h.y - f.y) * (h.y - f.y) AS d2
      FROM fcells f
      JOIN hcells h ON h.key = f.key AND h.id <> f.id
      WHERE (h.x - f.x) * (h.x - f.x) + (h.y - f.y) * (h.y - f.y) <= f.b2
    ),

    dense AS MATERIALIZED (
      -- twenty or more colleagues inside the radius: the 20th nearest of
      -- them IS the 20th nearest overall (every closer row lies inside
      -- the block too). The value directly — no join back to the feature.
      SELECT
        id,
        LEAST(round(sqrt((array_agg(d2 ORDER BY d2))[20]) * min(coslat))::int, 3000) AS isolation_m
      FROM block_rows
      GROUP BY id
      HAVING count(*) >= 20
    ),

    dense_ids AS MATERIALIZED (
      -- ONE row: the dense features' ids as an array. The planner
      -- estimates every CTE at one row and would nest-loop a join
      -- between two CTEs (rescanning, recomputing); an array membership
      -- test needs no estimate (Zürich z14: 539 x 531 rows, ~0 ms).
      SELECT COALESCE(array_agg(id), '{}'::bigint[]) AS ids FROM dense
    ),

    sparse AS (
      SELECT f.*
      FROM fcells f
      CROSS JOIN dense_ids d
      WHERE NOT (f.id = ANY(d.ids))
    ),

    sparse_pairs AS (
      -- the rest: ranked against the whole halo inside the cap disc;
      -- fewer than twenty inside the cap -> the cap
      SELECT
        s.id,
        COALESCE(
          LEAST(round(sqrt((array_agg(
            (h.x - s.x) * (h.x - s.x) + (h.y - s.y) * (h.y - s.y)
            ORDER BY (h.x - s.x) * (h.x - s.x) + (h.y - s.y) * (h.y - s.y)
          ))[20]) * min(s.coslat))::int, 3000),
          3000
        ) AS isolation_m
      FROM sparse s
      LEFT JOIN halo_pts h
        ON h.id <> s.id
        AND (h.x - s.x) * (h.x - s.x) + (h.y - s.y) * (h.y - s.y)
          <= (3000.0 / s.coslat) * (3000.0 / s.coslat)
      GROUP BY s.id
    ),

    isolation AS MATERIALIZED (
      -- ONE row: id -> value as a jsonb object, looked up per feature
      -- (a join between CTEs would be planned on one-row estimates)
      SELECT COALESCE(
        jsonb_object_agg(id::text, isolation_m), '{}'::jsonb
      ) AS m
      FROM (
        SELECT id, isolation_m FROM dense
        UNION ALL
        SELECT id, isolation_m FROM sparse_pairs
      ) ranked
    ),

    raw_features AS (
      SELECT
        ST_AsMVTGeom(location_3857, tile_bbox, 4096, 64, true) AS geom,
        color,
        parent_color,
        parent_slug,
        category_slug,
        category_identifier,
        category_order,
        CASE WHEN need_categories THEN pca.categories ELSE NULL::jsonb END AS categories,
        CASE WHEN need_sources THEN pso.sources ELSE NULL::jsonb END AS sources,
        importance,
        1 AS count,

        CASE WHEN need_name THEN
          CASE requested_language
            WHEN 'de' THEN COALESCE(i18n->>'name_de', name, '')
            WHEN 'en' THEN COALESCE(i18n->>'name_en', name, '')
            WHEN 'fr' THEN COALESCE(i18n->>'name_fr', name, '')
            WHEN 'it' THEN COALESCE(i18n->>'name_it', name, '')
            ELSE COALESCE(name, '')
          END
        ELSE ''::text
        END AS name,

        slug,
        CASE WHEN need_elevation THEN elevation ELSE NULL::int END AS elevation,
        -- the isolation stage's property (0079)
        (iso.m ->> places.id::text)::int AS isolation_m,
        NULL::int AS cell_x,
        NULL::int AS cell_y

      FROM ranked_places places
      LEFT JOIN poi_categories pca ON pca.geo_place_id = places.id
      LEFT JOIN poi_sources pso ON pso.geo_place_id = places.id
      CROSS JOIN isolation iso
      WHERE places.rn <= COALESCE(max_features_limit, 2147483647::bigint)

      ORDER BY importance DESC, places.id
    )

    SELECT INTO mvt, iso_features, iso_halo_rows
      ST_AsMVT(mvt.*, 'geoplaces', 4096, 'geom'),
      (SELECT count(*) FROM feats),
      (SELECT count(*) FROM halo)
    FROM (
      SELECT * FROM raw_features
      WHERE geom IS NOT NULL
    ) mvt;
  ELSE
      -- RAW PATH: full fields with categories/sources aggregation
      WITH
      sampled_pois AS MATERIALIZED (
        SELECT
          gp.id,
          gp.slug,
          gp.importance,
          gp.elevation,
          gp.i18n,
          gp.name,
          -- the ANCHOR category — primary_cat ranks by it (SYNC with
          -- geoplaces_cluster_membership: the two must agree)
          gp.kind_id,
          ST_Transform(gp.location, 3857) AS location_3857
        FROM geometries_geoplace gp
        WHERE gp.is_public = true
          AND gp.is_active = true
          AND gp.location && tile_bbox_4326
          AND EXISTS (
            SELECT 1 FROM geometries_geoplace_category gpc
            WHERE gpc.geo_place_id = gp.id
          )
          AND (
            categories_array IS NULL
            OR gp.id IN (
              SELECT gpc.geo_place_id
              FROM geometries_geoplace_category gpc
              JOIN categories_category cat ON gpc.category_id = cat.id
              WHERE cat.slug = ANY(categories_array)
            )
          )
          AND (
            categories_all_array IS NULL
            OR gp.id IN (
              SELECT gpc.geo_place_id
              FROM geometries_geoplace_category gpc
              JOIN categories_category cat ON gpc.category_id = cat.id
              WHERE cat.slug = ANY(categories_all_array)
              GROUP BY gpc.geo_place_id
              HAVING COUNT(DISTINCT cat.slug) = array_length(categories_all_array, 1)
            )
          )
          AND (
            category_tree_array IS NULL
            OR gp.id IN (
              SELECT gpc.geo_place_id
              FROM geometries_geoplace_category gpc
              JOIN categories_category cat ON gpc.category_id = cat.id
              LEFT JOIN categories_category parent ON cat.parent_id = parent.id
              LEFT JOIN categories_category grandparent ON parent.parent_id = grandparent.id
              WHERE cat.slug = ANY(category_tree_array)
                OR parent.slug = ANY(category_tree_array)
                OR grandparent.slug = ANY(category_tree_array)
            )
          )
      ),

      primary_cat AS (
        SELECT
          ranked.geo_place_id,
          cat.slug AS category_slug,
          cat.identifier AS category_identifier,
          cat."order" AS category_order,
          cat.color AS color,
          parent.slug AS parent_slug,
          parent.color AS parent_color
        FROM (
          SELECT
            gpc.geo_place_id,
            gpc.category_id,
            ROW_NUMBER() OVER (
              PARTITION BY gpc.geo_place_id
              ORDER BY (gpc.category_id = sp.kind_id) DESC, cat."order", cat.id
            ) AS rn
          FROM geometries_geoplace_category gpc
          JOIN categories_category cat ON gpc.category_id = cat.id
          JOIN sampled_pois sp ON sp.id = gpc.geo_place_id
        ) ranked
        JOIN categories_category cat ON ranked.category_id = cat.id
        LEFT JOIN categories_category parent ON cat.parent_id = parent.id
        WHERE ranked.rn = 1
      ),

      poi_categories AS (
        SELECT
          gpc.geo_place_id,
          jsonb_agg(
            jsonb_build_object(
              'slug', cat.slug,
              'identifier', cat.identifier,
              'name', cat.name,
              'color', cat.color
            ) ORDER BY cat."order"
          ) AS categories
        FROM geometries_geoplace_category gpc
        JOIN sampled_pois sp ON sp.id = gpc.geo_place_id
        JOIN categories_category cat ON gpc.category_id = cat.id
        GROUP BY gpc.geo_place_id
      ),

      poi_sources AS (
        SELECT
          gsa.geo_place_id,
          jsonb_agg(
            jsonb_build_object(
              'slug', o.slug,
              'source_id', gsa.source_id
            )
          ) AS sources
        FROM geometries_geoplacesourceassociation gsa
        JOIN sampled_pois sp ON sp.id = gsa.geo_place_id
        JOIN organizations_organization o ON gsa.organization_id = o.id
        WHERE o.slug IS NOT NULL
        GROUP BY gsa.geo_place_id
      ),

      places AS (
        SELECT
          sp.id,
          sp.slug,
          sp.location_3857,
          sp.importance,
          sp.elevation,
          sp.i18n,
          sp.name,
          pc.category_slug,
          pc.category_identifier,
          pc.category_order,
          pc.color,
          pc.parent_slug,
          pc.parent_color
        FROM sampled_pois sp
        JOIN primary_cat pc ON pc.geo_place_id = sp.id
      ),

      raw_features AS (
        SELECT
          ST_AsMVTGeom(location_3857, tile_bbox, 4096, 64, true) AS geom,
          color,
          parent_color,
          parent_slug,
          category_slug,
          category_identifier,
          category_order,
          CASE WHEN need_categories THEN pca.categories ELSE NULL::jsonb END AS categories,
          CASE WHEN need_sources THEN pso.sources ELSE NULL::jsonb END AS sources,
          importance,
          1 AS count,

          CASE WHEN need_name THEN
            CASE requested_language
              WHEN 'de' THEN COALESCE(i18n->>'name_de', name, '')
              WHEN 'en' THEN COALESCE(i18n->>'name_en', name, '')
              WHEN 'fr' THEN COALESCE(i18n->>'name_fr', name, '')
              WHEN 'it' THEN COALESCE(i18n->>'name_it', name, '')
              ELSE COALESCE(name, '')
            END
          ELSE ''::text
          END AS name,

          slug,
          CASE WHEN need_elevation THEN elevation ELSE NULL::int END AS elevation,
          NULL::int AS cell_x,
          NULL::int AS cell_y

        FROM places
        LEFT JOIN poi_categories pca ON pca.geo_place_id = places.id
        LEFT JOIN poi_sources pso ON pso.geo_place_id = places.id

        ORDER BY importance DESC
        LIMIT COALESCE(max_features_limit, NULL)::bigint
      )

      SELECT INTO mvt ST_AsMVT(mvt.*, 'geoplaces', 4096, 'geom') FROM (
        SELECT * FROM raw_features
        WHERE geom IS NOT NULL
      ) mvt;
  END IF;

  -- The stage's workload guard (design D4): the pair count comes from
  -- the statement's own materialized CTEs (no second pass); over the
  -- budget the statement already skipped the stage — the tile above was
  -- built WITHOUT the property (every place reads as isolated: nothing
  -- is hidden) and is cached as built. The warning is the signal.
  IF need_isolation AND iso_features * iso_halo_rows > 4000000 THEN
    RAISE WARNING
      'geoplaces isolation stage skipped for tile %/%/%: % features x % halo rows exceed the pair budget 4000000 (built and cached without isolation_m)',
      z, x, y, iso_features, iso_halo_rows;
  END IF;

  -- Cache the tile (cache_ttl_days <= 0 disables persistence)
  IF cache_ttl_days > 0 THEN
    INSERT INTO geometries_tile_cache (z, x, y, params_hash, tile_data, cache_version, expires_at)
    VALUES (
      get_geoplaces_for_tiles.z,
      get_geoplaces_for_tiles.x,
      get_geoplaces_for_tiles.y,
      cache_key,
      mvt,
      cache_version,
      NOW() + (cache_ttl_days::text || ' days')::interval
    )
    ON CONFLICT ON CONSTRAINT geometries_tile_cache_z_x_y_params_hash_key
    DO UPDATE
    SET tile_data = EXCLUDED.tile_data,
        expires_at = EXCLUDED.expires_at,
        cache_version = EXCLUDED.cache_version;
  END IF;

  RETURN mvt;
END;
$$ LANGUAGE plpgsql VOLATILE PARALLEL SAFE;
"""

#: The function body before this migration (0078's), verbatim — the
#: reverse SQL. Imported, not copied: it is the exact text 0078 installed.
PRE_0079_FUNCTION_SQL = importlib.import_module(
    "server.apps.geometries.migrations.0078_primary_category_is_the_anchor"
).FUNCTION_SQL


class Migration(migrations.Migration):
    elidable = True

    dependencies = [
        ("geometries", "0078_primary_category_is_the_anchor"),
    ]

    # Each RunSQL carries ONE statement (0077: multi-statement RunSQL
    # under psycopg3 applies only the last statement). The membership
    # helper and the grid-size function are unchanged and not re-run.
    operations = [
        # Purge BEFORE the function swap: rows written by the old body
        # must never outlive the deploy that replaces it (0077/0078
        # precedent). Its REVERSE purges too: Django replays the reversed
        # operation list back to front, so on the way back the old body
        # returns first and this runs LAST, clearing rows the new body
        # wrote (opted-in rows carry a property the old function cannot
        # produce).
        migrations.RunSQL(
            sql=CACHE_PURGE_SQL,
            reverse_sql=CACHE_PURGE_SQL,
        ),
        migrations.RunSQL(
            sql=FUNCTION_SQL,
            reverse_sql=PRE_0079_FUNCTION_SQL,
        ),
    ]

    # Appended as a trailing operation so it runs LAST forwards — after
    # the new body is in place (rows the old body wrote must not outlive
    # the deploy). Its reverse is a no-op: on the way back the FIRST
    # operation's reverse purges (see above).
    operations.append(
        migrations.RunSQL(
            sql=CACHE_PURGE_SQL,
            reverse_sql=migrations.RunSQL.noop,
        )
    )
