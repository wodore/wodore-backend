# Proposal: merge-transitland-duplicate-stations

## Why

The transport overlay and its basemap presence read Transitland's stops
tileset through a Martin **passthrough** (`transitland_stops`). Transitland
keeps one record per feed, so a station is several records: Zürich HB is six
(SBB's station, DelFi's and Trenitalia's stop entries, NS International's and
SNCF's stop areas, and SBB's own tram/bus hub "Zürich, Bahnhofplatz/HB"),
Basel SBB five, Bern five, and the Swiss feed alone lists many stations twice
under its two naming conventions ("Zürich, Binz" / "Zürich Binz", "Bern" /
"Bern, Bahnhof"). Collision culling hides the copies only while their icons
overlap (roughly to z15); above it a station draws twice and the chooser
lists it twice. The presence's Swiss-feed drop (#632) is a style workaround
that covers station-typed foreign copies inside Switzerland in the passive
layers only — not the interactive overlay, not stop-typed copies, nothing
outside Switzerland and no same-feed pair.

A merge cannot happen at serve time with the current stack: Martin's
passthrough proxies the upstream bytes and its post-processing offers only
MVT↔MLT conversion, hillshade and contours; MapLibre expressions cannot
compare features; Transitland has no cross-feed identity. Records can only be
merged where they are materialized, which means owning a refreshed copy — a
pipeline. That is larger than the "≤ 1 day, no new quota" bar set for this
lane, so this change proposes the design and asks for the decisions; **no
code ships with it.**

## What Changes

- **A materialized, merged copy of the stops.** A new `transit` app holds
  `TransitlandStop` rows refreshed from the z12 Transitland tiles (verified
  complete: every station of a z14 tile is in its z12 parent), a pure merge
  step, a run record, and a lean tile view (`transitland_stops_for_tiles`)
  exposing the same properties the passthrough serves today.
- **The merge.** Stations within 150 m collapse into one feature when their
  normalized names are equal (rule A — case-folded, accent-stripped,
  punctuation-insensitive, with the German `ae/oe/ue` transliteration so
  "Zuerich HB" is "Zürich HB"), or equal once generic station qualifiers are
  dropped (rule B — bahnhof, gare, stazione …: the tram/bus hub named after
  the station joins it), or when two feeds list the same heavy-rail station
  within 30 m under unrelated names (rule C — "Genève Cornavin" is
  "Genève", "Bâle Saint-Jean" is "Basel St. Johann"). Linked records form
  clusters that must fit the radius around their winner. The winner is the
  record of the most defining mode (rail before bus), then the most routes,
  then station over stop, then the home feed, then the umlaut spelling — so
  "Zürich HB" beats "Zuerich HB" and "Bern" (rail, 52 routes) beats
  "Bern, Bahnhof" (bus, 69 routes). The winner keeps its `onestop_id`, name,
  position and feed; it gains the union of route types, route ids and
  agencies; the absorbed records' platforms are re-parented to it; the
  absorbed ids are recorded on the winner.
- **Serving.** `martin_sync` emits the view as a Martin **table source**
  under the unchanged source id `transitland_stops`, with the same zoom
  range, attribution, MLT conversion and cache headers — and only once a
  complete sync exists; until then it keeps the passthrough, so the deploy is
  behaviour-neutral and the fallback automatic. Each published sync rotates
  the source's `?v=` through the tile asset registry.
- **Refresh.** `app transitland_sync` crawls the z12 tiles of a configured
  bounds (a django-q2 schedule row picks the cadence), is resumable, aborts
  on the upstream rate limit and never publishes a partial crawl.
- **Styles.** The presence's foreign-feed drop retires in a follow-up once
  the merged source is verified (separate PR, `map_seed`); the sort-key
  collision rule stays as it is.
- **No API version, no frontend change.** Same source id, same source layer
  name `stops`, same properties, same `promoteId`.

### Options at a glance

Evidence and costs are in `design.md` (D1). Effort is an estimate for this
repo's standards (pyrefly strict, tests, OpenSpec).

| #   | Where the merge lives                                      | Real merge? | New dependency / quota                                  | Effort    | Verdict                        |
| --- | ---------------------------------------------------------- | ----------- | ------------------------------------------------------- | --------- | ------------------------------ |
| O0  | Style filters + collision (status quo, extended)           | no          | none                                                    | hours     | interim mitigation only        |
| O1  | Martin post-processing of the passthrough                  | —           | —                                                       | —         | not possible (docs)            |
| O2  | Materialize from the REST API                              | yes         | REST quota, unused today; payload unverified            | 2–2.5 d   | second choice                  |
| O3  | **Materialize from the z12 tiles**                         | yes         | same tiles quota as the live map (a crawl per refresh)  | 2–2.5 d   | **recommended**                |
| O4  | Client-side (frontend)                                     | partial     | none                                                    | frontend  | rejected: per-tile, no union   |
| O5  | MVT filtering at the tile-router (njs/Lua)                 | no          | new runtime module in the router image                  | ≥ 2 d     | rejected                       |
| O6  | `martin cp` to MBTiles, post-process the archive           | yes         | same quota                                              | ≥ 2 d     | rejected: not simpler than O3  |
| O7  | Transitland Datasets bulk download                         | yes         | manual download, commercial licence to negotiate        | unknown   | not investigated further       |

## Capabilities

### New Capabilities

- `transitland-stop-merge`: the materialized stops copy, the merge rules
  (scope, radius, name matching, clustering, winner, union, re-parenting),
  the refresh job and its publish guard, the serving switch with automatic
  fallback and cache rotation.

### Modified Capabilities

(none — the presence's foreign-feed filter is a seed detail of the transport
presence style, not a spec'd requirement; its retirement is part of this
capability's rollout and a `map_seed`, with no API change)

## Impact

- **New app** `server/apps/transit`: `TransitlandStop`, `TransitlandSyncRun`
  (+ `TimeStampedModel`), migrations creating the tile view
  `transitland_stops_for_tiles` (the `huts_for_tiles` pattern),
  `merge.py` (pure functions, no I/O), `mvt.py` (a small MVT reader for point
  features — the project has no vector-tile dependency), the command
  `transitland_sync`, settings `TRANSITLAND_SYNC_BOUNDS` /
  `TRANSITLAND_SYNC_ZOOM` / `TRANSITLAND_SYNC_CONCURRENCY` through the env
  registry (the key stays `TRANSITLAND_API_KEY`).
- `server/apps/huts/management/commands/martin_sync.py` and
  `tile_server/config/martin.yaml`: the `transitland_stops` source becomes a
  generated table source when a complete run exists, else the passthrough as
  today; `tests/apps/huts/test_martin_sync_config.py` extended.
- `server/apps/basemaps/tile_assets.py`: the `transitland_stops` tile source
  joins the computed `?v=` registry (current run id).
- `server/apps/basemaps/seed_lib.py` (follow-up PR): remove
  `_transport_presence_not_a_foreign_twin` from the station filters;
  `STYLE_COMPOSITION_REVISION` bump; `app map_seed` on the environment.
- **Deploy**: migrate → `transitland_sync` (first full crawl on the
  environment, needs the Transitland key there — staging and production
  already hold it for Martin) → `martin_sync` (automatic in the deploy job)
  → Martin restart. The django-q2 schedule row is created in the admin, as
  the `martin_asset_watch` row was.
- **Data licence**: the merged copy is a derived dataset built from GTFS
  feeds of mixed licences; today's passthrough redistributes the same
  records unmodified. To be confirmed against Transitland's terms before
  PR B switches the source (Open question Q5).
- **Frontend** (`wodore-frontend-quasar`, read-only here): none. The popup
  reads `stop_name`, `onestop_id`, `operator_name` and `route_types_basic`
  from the feature — all kept, with Transitland's serialization.
