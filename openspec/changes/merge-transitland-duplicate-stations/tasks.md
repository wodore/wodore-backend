## 1. Data model and tile view (PR A)

- [ ] 1.1 New app `server/apps/transit` (`INSTALLED_APPS`, admin tab): `TransitlandSyncRun` (status, bounds, zoom, counters, error, `is_current` with a partial unique index), `TransitlandSyncTile` (run, z, x, y, status, feature count), `TransitlandStop` (identity pk, `run` FK PROTECT, `onestop_id` indexed non-unique, feed and stop ids, `stop_name`, `location_type`, `parent` self-FK, `location` Point(4326) GiST, route type/id arrays, agencies jsonb, operator and admin fields, `merged_from` jsonb, `TimeStampedModel`)
- [ ] 1.2 Migration creating the view `transitland_stops_for_tiles` over the current run with Transitland's property names and serialization (`parent_station` nullable text, `array_to_json(...)::text` for the two arrays); reverse migration drops it
- [ ] 1.3 Publish helper: mark a run current and demote the previous one in one transaction; delete a superseded run with its rows once it is no longer current
- [ ] 1.4 Tests: a partial run is never exposed; publishing swaps atomically; a failed run leaves the current one

## 2. MVT reader and recorded fixtures (PR A)

- [ ] 2.1 `server/apps/transit/mvt.py`: a dependency-free reader for the `stops` layer of a Transitland tile (varint tags, point geometries, string/number/bool values)
- [ ] 2.2 Fixture of the recorded sample (63 z14 tiles around the seven cities; the 39 clusters and the must-not-merge pairs) committed under `tests/fixtures/transitland/` in a compact form; the reader is tested against one small recorded z12 tile
- [ ] 2.3 Schema check per record (`onestop_id`, `stop_name`, `location_type`, geometry required; unknown attributes ignored, a missing one fails the run)

## 3. Merge rules (PR A)

- [ ] 3.1 `server/apps/transit/merge.py` — pure functions: `normalize_name`, `names_match` (normal form equal or equal under the `ae/oe/ue` transliteration), `strip_qualifiers`, candidate scope (stations + standalone stops, a station on at least one side), 150 m haversine radius
- [ ] 3.2 Rules A (name), B (qualifier-insensitive), C (different feeds, both rail, ≤ 30 m); thresholds and the qualifier list as module constants
- [ ] 3.3 Clustering: union-find over the linked pairs, winner-first anchor radius (members farther than 150 m from the winner split off)
- [ ] 3.4 Winner ranking (mode rank → route count → station over stop → home feed → non-ASCII spelling → name, id) and the merge (union of route types, route ids and agencies; `merged_from`); platforms of absorbed records re-parented
- [ ] 3.5 Tests from the recorded sample: every scenario of the spec — Zürich HB (six records), Bern, Basel SBB, Basel Bad Bf, Basel St. Johann / "Bâle Saint-Jean", Genève / "Genève Cornavin", Chur, Lugano (FLP stays), St. Gallen, the comma pairs (Zürich Binz, Friesenberg, Saalsporthalle, St. Gallen Schülerhaus …), the Lancy-Pont-Rouge split, the must-not-merge neighbours, determinism (same input, same winners)

## 4. The sync command (PR A)

- [ ] 4.1 `app transitland_sync`: enumerate the z12 tiles of `TRANSITLAND_SYNC_BOUNDS` (env registry; default the Alps box), fetch with bounded concurrency (`TRANSITLAND_SYNC_CONCURRENCY`), timeout and retries on 5xx, abort on 429 / 401 / 403, per-tile progress rows, `--resume`, `--dry-run`, `--bounds`, `--fixture`, `--report`
- [ ] 4.2 Key resolution through the existing `TRANSITLAND_API_KEY` setting like `martin_sync`; no key → the command refuses with a clear message unless `--fixture` is given
- [ ] 4.3 Report: counters and the full cluster list (winner, members, rule, distance) to stdout and the report file; q2 error reporter picks up failures
- [ ] 4.4 Tests with a stubbed HTTP layer (a fake tile server serving recorded tiles): complete run publishes, 429 aborts without publishing, resume skips finished tiles, dry run writes nothing
- [ ] 4.5 Run on staging: a dry run, then a real run; review the cluster report; record crawl time, tile count and the merged tiles' size

## 5. Serving switch (PR B)

- [ ] 5.1 `martin_sync`: when a current run exists, emit the `transitland_stops` table source over the view (typed properties, `location` Point(4326), extent 4096, buffer 16, z11–z14, the passthrough's cache header, `convert_to_mlt: auto`, attribution) instead of the passthrough entry; log which one was generated
- [ ] 5.2 `tests/apps/huts/test_martin_sync_config.py`: no run → passthrough identical to today's; current run → table source, no passthrough entry
- [ ] 5.3 `basemaps/tile_assets.py`: register `transitland_stops` as a computed tile-source version (current run id + `finished_at`) so `?v=` rotates per publish; test the rotation
- [ ] 5.4 django-q2 schedule row for `transitland_sync` on staging and production (admin, as `martin_asset_watch`); cadence per Q3
- [ ] 5.5 AGENTS.md: the transit app, the deploy order (migrate → `transitland_sync` once → `martin_sync` → Martin restart), bounds and cadence settings, the fallback and rollback, the lane workflow (`--fixture`)
- [ ] 5.6 Verify on staging with the lane-martin procedure: the overlay and the presence render from the table source (same properties, `promoteId`), Zürich HB draws once at z16, the MLT path works, the served tiles are lighter than the passthrough's

## 6. Retire the style workaround (PR C)

- [ ] 6.1 Remove `_transport_presence_not_a_foreign_twin` from the three station filters in `seed_lib.transport_presence_style`; bump `STYLE_COMPOSITION_REVISION`; update `tests/apps/basemaps` (the foreign-feed scenarios become merge scenarios of the transit app)
- [ ] 6.2 `app map_seed` on the environments after deploy; frames of Bern, Zürich and Basel (presence on, overlay on) compared with the passthrough

## 7. Decisions to take before PR B

- [ ] 7.1 Q1 Transitland plan and live tile usage; Q3 cadence
- [ ] 7.2 Q2 coverage bounds (Alps first, wider later, or Professional tier)
- [ ] 7.3 Q4 taste calls on rules B and C, the qualifier list and the radii
- [ ] 7.4 Q5 licence review of the stored merged copy (Transitland terms, feed licence flags)
- [ ] 7.5 Q6 low-zoom weight after the staging measurement (table source vs a function source withholding platforms below z14)
- [ ] 7.6 Q7 interim: extend the presence's foreign-feed drop to the interactive overlay, or wait
