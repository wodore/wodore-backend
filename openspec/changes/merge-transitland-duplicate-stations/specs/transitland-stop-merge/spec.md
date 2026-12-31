## ADDED Requirements

### Requirement: Materialized stop copy published per sync run
The system SHALL keep a materialized copy of Transitland's stop records
written per sync run and SHALL expose exactly one complete run to the tile
source at a time. A run that did not finish — interrupted, rate-limited or
rejected by the upstream — SHALL NOT be published, and a failed run SHALL
NOT withdraw the previously published run. A published run SHALL be
replaceable only by the next complete one, in one transaction.

#### Scenario: A partial crawl is never served

- **WHEN** a refresh stops after fetching part of the bounds (upstream
  error, rate limit, process restart)
- **THEN** the tile source keeps serving the previous complete run and the
  aborted run is marked failed with its counters

#### Scenario: Publishing is atomic

- **WHEN** a refresh completes and publishes
- **THEN** the tile source switches to the new run's rows in a single
  transaction and the previous run's rows are removed afterwards

### Requirement: Candidate scope and radius
The merge SHALL consider stations (`location_type` 1) and standalone stops
(`location_type` 0 without a parent) as candidates, SHALL only link a pair
when at least one of the two is a station and the two lie within 150 m, and
SHALL never merge a platform (a `location_type` 0 record with a parent).

#### Scenario: A station's platforms stay separate records

- **WHEN** the Swiss feed lists the stop area "Zürich, SBB-Werkstätte" and
  a platform of the same name carrying the same `onestop_id`
- **THEN** both records are stored and served: the platform keeps its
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
`route_types`, `route_onestop_ids` and agencies (sorted, distinct), and
SHALL record every absorbed record's `onestop_id`, feed and name. Every
platform whose parent was absorbed SHALL point at the winner afterwards, so
its `parent_station` property stays present. The tile source SHALL serve
the winner's properties under Transitland's names and serialization
(`route_types_basic` as a JSON array text such as `"[2, 3]"`).

#### Scenario: A bus-plus-rail station keeps both modes

- **WHEN** "Zürich, Binz" (bus) and "Zürich Binz" (rail) merge
- **THEN** the served record is "Zürich Binz", `route_types_basic`
  `"[2, 3]"`, with the union of both route id lists, and `merged_from`
  names "Zürich, Binz"

#### Scenario: Platforms of an absorbed hub follow the station

- **WHEN** "Bern, Bahnhof" is absorbed into "Bern"
- **THEN** each platform that named "Bern, Bahnhof" as its parent names
  "Bern" afterwards and is still hidden behind its station below the
  detail zoom

#### Scenario: Absorbed records are not served

- **WHEN** the merged copy is tiled
- **THEN** no feature carries an absorbed record's identity: Zürich HB
  appears once in its z12 tile

### Requirement: Refresh job safety
The refresh SHALL fetch the configured bounds at zoom 12 with bounded
concurrency, SHALL abort without publishing on an upstream rate-limit or
authorization response, SHALL be resumable without refetching finished
tiles, SHALL support a dry run that reports the clusters without writing,
and SHALL accept a fixture instead of the crawl for environments without
an API key. Every run SHALL report its counters and every cluster with the
linking rule and distance.

#### Scenario: Rate limit stops the crawl

- **WHEN** Transitland answers 429 during a crawl
- **THEN** the run is marked failed with the reason, no further tile is
  requested, and the served copy is unchanged

#### Scenario: An interrupted crawl resumes

- **WHEN** a run is resumed after a process restart
- **THEN** only the tiles not yet fetched are requested from Transitland

#### Scenario: Review without a key

- **WHEN** `transitland_sync --fixture <file> --dry-run` runs on a lane
- **THEN** the command prints the clusters it would create and writes
  nothing

### Requirement: Serving switch with fallback
`martin_sync` SHALL generate the `transitland_stops` source as a table
source over the materialized view when a complete run exists and SHALL
otherwise generate today's passthrough unchanged. The table source SHALL
keep the source id, the source layer's property names and serialization,
`promoteId`'s `onestop_id`, the zoom range 11–14, the attribution, the MLT
conversion and the cache headers. Publishing a run SHALL rotate the
source's tile version so the served style documents carry new tile URLs.

#### Scenario: No run keeps today's configuration

- **WHEN** `martin_sync` runs on an environment where `transitland_sync`
  never completed (a lane without a key)
- **THEN** the generated `transitland_stops` entry is the passthrough with
  the resolved `apikey` header, as before

#### Scenario: A complete run switches the source

- **WHEN** a run is current and `martin_sync` runs
- **THEN** the generated `transitland_stops` entry is the table source over
  `transitland_stops_for_tiles` and the passthrough entry is gone

#### Scenario: Publishing rotates the tile URLs

- **WHEN** a new run becomes current
- **THEN** the `transitland_stops` tile version changes and the served
  transport styles reference the new `?v=`
