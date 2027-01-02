## ADDED Requirements

### Requirement: On-the-fly merge proxy
The system SHALL merge duplicate Transitland stop records on the fly in a
tile endpoint (`/tiles/transitland_stops/{z}/{x}/{y}.pbf`, zooms 11–14)
that fetches Transitland's tiles with the API key from the Django settings,
and SHALL NOT keep a copy of the stop records outside a per-tile cache. A
z12–z14 tile SHALL be computed from its z12 parent tile; a z11 tile from
Transitland's z11 tile. The endpoint SHALL answer a Mapbox Vector Tile with
the records intersecting the requested tile, including the upstream's tile
buffer, and nothing else (no feature, lookup, bbox or JSON access).

#### Scenario: A z14 tile is served from its z12 parent

- **WHEN** `14/{x}/{y}.pbf` is requested for a city tile
- **THEN** the response is an MVT tile holding the stations, standalone
  stops and platforms whose position lies within the requested tile plus
  80 px of buffer, computed from the z12 parent tile and its neighbours,
  and no z14 tile is fetched from Transitland

#### Scenario: z11 keeps the upstream's sample

- **WHEN** a z11 tile is requested
- **THEN** it is computed from Transitland's z11 tile and its neighbours,
  so the z11 band shows the same density as before the merge

#### Scenario: Outside the range

- **WHEN** the zoom is not 11–14, or x and y do not name a tile of that
  zoom
- **THEN** the endpoint answers 404 and nothing is cached

### Requirement: Neighbourhood-complete merge
The proxy SHALL compute the clusters of a tile over the features of that
tile and of its eight neighbours at the parent zoom before it serves the
tile's own features, so that every tile that serves a record merges it
identically. The proxy SHALL NOT write a merged result unless all nine
upstream tiles were loaded, decoded and passed the schema check.

#### Scenario: A pair across a tile border

- **WHEN** the hub "Zürich Wiedikon, Bahnhof" lies 52 m from the rail
  station "Zürich Wiedikon" and the border of two z12 tiles runs between
  them
- **THEN** the hub is absorbed, "Zürich Wiedikon" is served once, and the
  tiles on both sides of the border agree on it

#### Scenario: All or nothing

- **WHEN** one of the nine upstream tiles of a neighbourhood cannot be
  loaded, decoded or understood
- **THEN** the requested tile is answered with Transitland's own tile for
  that zoom, unmerged, no merged result is cached, and the failure is
  logged as a warning

#### Scenario: Adjacent tiles agree

- **WHEN** the audit builds a tile and its neighbours and compares every
  record that two of them both serve
- **THEN** each such record resolves to the same winner with the same
  properties in both tiles

### Requirement: Candidate scope and radius
The merge SHALL consider stations (`location_type` 1) and standalone stops
(`location_type` 0 without a parent) as candidates, SHALL only link a pair
when at least one of the two is a station and the two lie within 150 m, and
SHALL never merge a platform (a `location_type` 0 record with a parent).

#### Scenario: A station's platforms stay separate records

- **WHEN** the Swiss feed lists the stop area "Zürich, SBB-Werkstätte" and
  a platform of the same name carrying the same `onestop_id`
- **THEN** both records are served: the platform keeps its
  `parent_station` and is never absorbed by the station

#### Scenario: Two standalone stops do not merge

- **WHEN** Flixbus and DelFi both list "Basel Bad Bf (FlixTrain)" as a
  standalone stop at the same position
- **THEN** the two records stay separate (neither is a station), whatever
  their distance

#### Scenario: Distance limits the pairs

- **WHEN** "Zürich Selnau" (rail) and "Zürich Selnau, Bahnhof" lie 175 m
  apart
- **THEN** they are not linked

### Requirement: Name matching
Two candidate records SHALL be linked when their stop names are equal after
normalization: Unicode NFKD, combining marks stripped, case-folded, every
non-alphanumeric run collapsed to one space; names SHALL also be linked when
they become equal under the German transliteration (`ue` → `u`, `oe` → `o`,
`ae` → `a`). Digits SHALL be significant.

#### Scenario: ASCII and uppercase spellings of the same station

- **WHEN** SNCF lists "Zuerich HB", Trenitalia "ZUERICH HB" and SBB
  "Zürich HB"
- **THEN** the three records are linked

#### Scenario: Comma spellings of one stop area

- **WHEN** the Swiss feed lists "Zürich, Binz" and "Zürich Binz" 22.7 m
  apart
- **THEN** they are linked

#### Scenario: Numbered stops are distinct

- **WHEN** "Lugano, Piazza Molino Nuovo" and "Lugano, Piazza Molino Nuovo
  2" lie 81 m apart
- **THEN** they are not linked

### Requirement: Qualifier-insensitive matching
Two candidate records SHALL also be linked when their names are equal after
the generic station qualifier tokens (`bahnhof`, `bahnhofplatz`,
`hauptbahnhof`, `hbf`, `hb`, `bf`, `bhf`, `gare`, `stazione`, `station`)
are dropped from both names, provided neither remainder is empty.

#### Scenario: The hub named after its station joins it

- **WHEN** "Bern, Bahnhof" (tram and bus, 69 routes) lies 115 m from
  "Bern" (rail, 52 routes)
- **THEN** they are linked

#### Scenario: A qualifier that is part of the name stays

- **WHEN** "Zürich, Bahnhofquai/HB" lies 134 m from "Zürich HB"
- **THEN** they are not linked (the remainders "Zürich Bahnhofquai" and
  "Zürich" differ)

### Requirement: Cross-feed rail copies
Two candidate records of different feeds SHALL be linked regardless of
their names when both carry the basic route type 2 (rail) and lie within
30 m.

#### Scenario: A foreign operator's name for the station

- **WHEN** SNCF lists "Genève Cornavin" 1.8 m from the Swiss record
  "Genève"
- **THEN** they are linked

#### Scenario: A translated name

- **WHEN** SNCF lists "Bâle Saint-Jean" 16.1 m from "Basel St. Johann"
- **THEN** they are linked

#### Scenario: A nearby railway of another name stays apart

- **WHEN** "Lugano FLP" (rail, one route) lies 67–77 m from the bus hub and
  the Trenord copy of "Lugano" and 122 m from "Lugano" itself
- **THEN** it is not linked to any of them

### Requirement: Clusters keep the winner's radius
Linked records SHALL form clusters transitively; within a cluster the
winner SHALL be chosen first and every member farther than 150 m from the
winner SHALL be split off the cluster.

#### Scenario: A chain does not drag a distant stop in

- **WHEN** the SNCF copy of "Lancy-Pont-Rouge" lies 115 m from the Swiss
  record and 133 m from the bus hub "Lancy-Pont-Rouge, gare", which lies
  241 m from the Swiss record
- **THEN** the SNCF copy joins "Lancy-Pont-Rouge" and the hub stays a
  record of its own

### Requirement: Winner selection
Each cluster SHALL be reduced to one record, chosen by, in order: the most
defining mode (the lowest basic route type in the overlay's mode priority —
rail, tram, metro, monorail, funicular, gondola, cablecar, ferry,
trolleybus, bus), the most routes, a station over a stop, the home feed of
the record's country (`f-u0-switzerland` for CH), the spelling with
non-ASCII letters, then name and `onestop_id` lexicographically. The choice
SHALL be deterministic for the same input.

#### Scenario: Zürich HB

- **WHEN** the cluster holds SBB's "Zürich HB" (101 rail routes), DelFi's
  copy (19), the NS, SNCF and Trenitalia copies (one each) and SBB's
  tram/bus hub "Zürich, Bahnhofplatz/HB" (36 tram and bus routes)
- **THEN** SBB's "Zürich HB" is the winner

#### Scenario: The rail record keeps the main station's name

- **WHEN** "Bern, Bahnhof" (bus, 69 routes) merges into "Bern" (rail, 52
  routes)
- **THEN** "Bern" is the winner — the mode rank comes before the route
  count

#### Scenario: Spelling breaks a tie

- **WHEN** two non-home rail records of one station carry the same number
  of routes, "Zuerich HB" and "Zürich HB"
- **THEN** "Zürich HB" is the winner

### Requirement: Content of a merged record
The winner SHALL keep its `onestop_id`, name, position, feed, operator and
`location_type`, SHALL carry the union of the cluster's `route_types_basic`,
`route_types`, `route_onestop_ids`, `agencies` and `agency_onestop_ids`
(sorted, distinct, in Transitland's serialization — `route_types_basic` as
a JSON array text such as `"[2, 3]"`), and every other attribute of an
unmerged record SHALL be served unchanged. The `routes` attribute SHALL be
omitted from every served record, and no property SHALL be added. A
platform's `parent_station` SHALL be served verbatim.

#### Scenario: A bus-plus-rail station keeps both modes

- **WHEN** "Zürich, Binz" (bus) and "Zürich Binz" (rail) merge
- **THEN** the served record is "Zürich Binz", `route_types_basic`
  `"[2, 3]"`, with the union of both route id lists

#### Scenario: Absorbed records are not served

- **WHEN** a tile containing Zürich HB is served
- **THEN** no record carries an absorbed copy's identity: Zürich HB appears
  once, with the unioned route types and route ids of its six records

#### Scenario: Platforms keep their parent

- **WHEN** a platform names "Bern, Bahnhof" as its parent and the hub is
  absorbed into "Bern"
- **THEN** the platform is served with its `parent_station` value unchanged
  and still hides behind a station below the detail zoom

### Requirement: Tile cache and freshness
The proxy SHALL cache Transitland's tiles and its merged results per tile
in a database cache keyed by tile coordinates and the merge revision, with
a time to live in days (default four). A repeated request for a cached tile
SHALL be answered without contacting Transitland; an upstream tile SHALL be
fetched at most once per time to live however many tiles use it. An expired
entry SHALL keep serving while exactly one request refreshes it, and on an
upstream failure an expired merged result SHALL be served for up to seven
days. The cache SHALL hold encoded tiles only — no stop records outside it.

#### Scenario: One build serves a tile family

- **WHEN** the z12 parent, its four z13 children and its sixteen z14
  children are requested, then requested again
- **THEN** the first round triggers one build and at most nine upstream
  fetches (the 3×3 neighbourhood, each tile once), and the second round
  none

#### Scenario: A neighbour's tile is not fetched twice

- **WHEN** two tiles that share a border are built within the same time to
  live
- **THEN** the upstream tile they both need is fetched once

#### Scenario: Expiry refreshes once

- **WHEN** an entry has expired and several requests for its tile arrive
  together
- **THEN** one request rebuilds it and the others are answered from the
  expired entry

#### Scenario: A new merge revision rebuilds

- **WHEN** the merge revision changes
- **THEN** the cached results of the previous revision are not served and
  every requested tile is rebuilt

### Requirement: Upstream switch with fallback
`martin_sync` SHALL render the `transitland_stops` passthrough with the
proxy as its upstream and without the API key header when
`TRANSITLAND_PROXY_UPSTREAM` is set, and SHALL otherwise render today's
configuration (Transitland direct, resolved `apikey` header) unchanged. The
source id, the `.mlt` tile URLs, the MLT encoding, the zoom range 11–14, the
attribution, the cache headers and the CDN tags SHALL NOT change through the
switch. The source SHALL carry a tile version derived from the merge
revision, so that a new revision rotates the `?v=` of every served transport
style.

#### Scenario: No setting keeps today's configuration

- **WHEN** `martin_sync` runs where `TRANSITLAND_PROXY_UPSTREAM` is empty
  (a lane, an environment before the switch)
- **THEN** the generated `transitland_stops` entry is the direct passthrough
  with the resolved `apikey` header, byte for byte as before

#### Scenario: The setting switches the upstream

- **WHEN** `TRANSITLAND_PROXY_UPSTREAM` is set and `martin_sync` runs
- **THEN** the `transitland_stops` entry's URL points at the proxy, the
  entry carries no `apikey` header, and nothing else in the entry changed

#### Scenario: A revision rotates the tile URLs

- **WHEN** the merge revision changes
- **THEN** the `transitland_stops` tile version changes and the served
  transport styles reference the new `?v=`

### Requirement: Attribution and licence compliance
The catalog's Transitland attribution SHALL link the name "Transitland" to
`https://www.transit.land/terms`. The stops SHALL be exposed as the map's
tiles only — never through a standalone data API. Before the proxy is
switched on in production, the feeds whose records the covered region's
tiles carry SHALL have been audited for their licence terms, and the app's
terms of use SHALL carry a disclaimer of the liability of Interline and the
data's licensors. A feed excluded by the audit SHALL have its records
dropped before the merge.

#### Scenario: The attribution links the terms

- **WHEN** the map catalog is seeded
- **THEN** the transport layer's Transitland attribution and its legend link
  point at `https://www.transit.land/terms`

#### Scenario: Tiles only

- **WHEN** a client looks for a way to retrieve the stops outside the map's
  tile URLs
- **THEN** the API offers none: no feature, lookup, bbox or JSON endpoint
  for stops, the tile endpoint answers zooms 11–14 only and is not part of
  the OpenAPI schema

#### Scenario: An excluded feed disappears

- **WHEN** a feed is listed for exclusion after the licence audit
- **THEN** no record of that feed is served in any tile, and the clusters
  that contained its records are recomputed without them

### Requirement: The presence's foreign-feed drop retires
The transport presence SHALL NOT drop foreign-feed records inside
Switzerland once the proxy serves the `transitland_stops` source: the
merge has absorbed the copies the drop was hiding, and the drop would hide
a merged station whose winner is a foreign record.

#### Scenario: A foreign-record winner draws

- **WHEN** a station inside Switzerland is merged and the winner is a
  record of a foreign feed
- **THEN** the presence serves it like any other station of its mode
