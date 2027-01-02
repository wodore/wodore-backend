"""Idempotent seed for the map layer catalog (``basemap_seed`` pattern).

Provisions slots, parameters, attribution organizations, the CH
coverage, the style templates and every layer the frontend hardcodes
today (helpers in ``seed_lib``; big authored basemap styles from
``fixtures/styles/``). Re-running updates changed fields and reports; it
never deletes rows a curator added on top.

Style content is owned by content fingerprint (openspec
``map-style-templates`` D7). Every template row and every layer row the
seed writes carries a ``seed_digest`` of its style content — a
template's ``document`` and ``bindings_schema`` (a schema-only edit makes
the row customized exactly like a document edit); a row's inline
``style``, its ``style_bindings`` and WHICH template it binds (a curator
re-binding a row is an edit; an untouched row follows a seed-side change
of template) — and a re-run overwrites that content only while it still
hashes to the recorded digest. A hand edit survives re-seeds and is
reported as *customized*; ``--force-styles`` reclaims it.

Fingerprints and comparisons run over the number-normalized canonical
form (``binding.normalized_json``): the admin editor's JSON round-trip
turns every ``5.0`` into ``5``, and a stored document that differs from
the seed in number form only IS the seed's document — not rewritten, not
reported customized (review round 3, B1).

The seed never changes a row's style-source kind behind the owner's
back. An inline row whose seed definition binds a template is re-bound
only when nothing speaks for a hand edit since the last seed: no digest
recorded (a database from before the change — written and claimed as
every deploy did, and for the ten POI overlays reported against the
committed reference fixture, ``fixtures/style_parity/``) or a digest
still matching the stored content (the converting run after the previous
release seeded it inline). Anything else — a hand edit, or a *detached*
row, which the detach action leaves with the digest of its bound days —
is left untouched (style, rules version, ignore list), reported as
*detached* and re-attached only by ``--force-styles``. A stored bound row
whose seed definition is inline again (a rollback, redeploy) is claimed
like a first run.

All other seeded fields (names, descriptions, ``config``, legends,
category and attribution links) keep being rewritten on every run. The
names are localized catalog data (``AMENITY_NAMES``): the German master
in ``name``, the other languages in ``i18n`` — both seed-owned and
rewritten like the name. A ``MapLayer`` or ``MapStyleTemplate`` row
whose seeded values all equal the stored ones is not written at all —
its ``modified`` timestamp stays put, so a no-op deploy rotates no
``?v=`` token; the small registries (slots, parameters, organizations,
coverage, legend links) are written only when they changed too.
Recording a digest on an otherwise unchanged row (a database from before
the fingerprints) is a digest-only UPDATE that keeps ``modified`` too
(``_write_row``).

Every style document about to be written — inline, or bound from a
template × the row's bindings — is validated BEFORE the first style
write (profile stack, schema, parameter tokens, rules version, styl, and
the forwarded-cluster-params rule of ``tile_extra_params``, the
density rule of openspec ``poi-density-rank`` — a filter or sort key
reading ``isolation_m`` needs ``tile_extra_fields`` and an
``isolation_floor`` on the same row, plates and twins read neither): a
bad seed definition aborts the command with nothing style-related
written.
Templates are seeded before the layer rows that bind them.

Slots and anchors are seed-owned data too (``SLOTS``, the basemaps'
``anchors``): an overlay's slot names the stratum of every basemap it
renders in, and each basemap row names — per slot — the layer its
overlays render below. The gate checks the anchors of every basemap
definition with a document of ours against that document (an anchor
naming a layer the style lacks would silently drop the slot to the top
of the map — the stacking fixed here); an external ``style_url`` row is
verified against its committed layer snapshot by the test suite. On a
database seeded before the slots existed the run creates the new slot
rows, moves the overlays and rewrites the anchors — style content stays
with its owner (see below), so a hand-edited overlay changes its slot and
nothing else.

The write phase itself — every template, then every layer row — runs in
ONE transaction (review round 3, S6): a failure between the two leaves no
rewritten template behind whose bound rows were never validated against
it (the serve-time guard would keep those layers out until the next
run). The gate stays BEFORE the transaction.
"""

from __future__ import annotations

import contextlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, override

import pgtrigger

from django.contrib.gis.geos import MultiPolygon, Polygon
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import Count, Manager, Model

from server.apps.basemaps import binding
from server.apps.basemaps import seed_lib as lib
from server.apps.basemaps.models import (
    MapCoverage,
    MapLayer,
    MapLayerAttribution,
    MapLayerCategory,
    MapLayerParameter,
    MapLegend,
    MapLegendItem,
    MapLegendLink,
    MapLegendSection,
    MapParameter,
    MapSlot,
    MapStyleTemplate,
    _validate_style_document,
)
from server.apps.basemaps.resolution import TOKEN_RE_INLINE, strip_style_comments
from server.apps.basemaps.validation import SUBSET_REVISION, VERSION_RE, walk_tokens
from server.apps.external_links.models import ExternalLink
from server.apps.organizations.models import Organization

FIXTURES = Path(__file__).resolve().parent.parent.parent / "fixtures" / "styles"

#: The twenty pre-conversion POI overlay documents (openspec
#: map-style-templates D9): the reference a digest-less POI row is
#: compared against and reported on its first claim, and the parity
#: test's fixture.
PARITY_FIXTURES = (
    Path(__file__).resolve().parent.parent.parent / "fixtures" / "style_parity"
)

#: The @maplibre/maplibre-gl-style-spec release the CI styl validation
#: targets (``.github/workflows/test.yml`` — map-style-spec job) — the
#: rules ``version`` recorded on ``full`` inline rows. Subset rows carry
#: ``SUBSET_REVISION`` from ``basemaps.validation`` instead.
STYLE_SPEC_VERSION = "26.4.4"

#: External-derived styles (vendored upstream documents) skip styl
#: wholesale via ``styl_ignored_rules: ["*"]`` — one row-level
#: mechanism that eventually replaces the CI workflow's EXTERNAL_DERIVED
#: skip list (kept for now as defense in depth; same slugs, see
#: ``.github/workflows/test.yml``).

#: The overlay slots, bottom to top — the stratum of every basemap an
#: overlay renders in (owner 2026-12-10: "hut is below ski routes and
#: other more base layers" — routes and areas are the base layers, place
#: icons belong above them). Each basemap row carries one ANCHOR per slot
#: (``anchors``) naming the basemap layer the slot's overlays render
#: below, and the client inserts an overlay before its slot's anchor:
#:
#: * ``background`` — area overlays (steep slopes, protected areas,
#:   guard-dog zones): above the base fills, under the line work;
#: * ``routes`` — line overlays (hiking, MTB, cycling, ski slopes, ski
#:   tours, snowshoe routes): above the road network, under every label;
#: * ``places`` — point/symbol overlays (huts, accommodations, transport
#:   stops, the ten POI families): at the label band, under the main
#:   place and peak labels — where the passive presence sits too;
#: * ``ways`` — the slot every non-area overlay shared before the split.
#:   Kept as the reserve (and for rows the seed does not define): its
#:   anchor is the label band as well.
#:
#: Distinct anchors are the point: before the split, lines and icons
#: shared one insertion point and the client's toggle order decided the
#: stacking (the ski route toggled after the huts drew over them). The
#: seed's anchors sit at different depths of every basemap, so a slot
#: always renders above the slots beneath it. ``order`` sorts the slot
#: registry itself (lower renders beneath).
SLOTS: list[dict[str, Any]] = [
    {"slug": "background", "label": "Background (area overlays)", "order": 0},
    {"slug": "routes", "label": "Routes (line overlays)", "order": 1},
    {"slug": "places", "label": "Places (point/symbol overlays)", "order": 2},
    {"slug": "ways", "label": "Ways (reserve slot, at the label band)", "order": 3},
]

#: Anchor definitions shared by basemap rows (copies — a row's ``anchors``
#: is written to the database as its own value).
#:
#: The three Maptoolkit-derived basemaps (the product pair and the
#: upstream reference) share their layer ids; only the hillshade layer
#: differs between the hill and the server-relief variant.
#: ``routes`` sits above the whole road network (cycling and MTB routes
#: run ON roads — under the road fill they would vanish) and below the
#: first label; ``places``/``ways`` at the keeper band bottom
#: (``seed_lib.KEEPER_LABEL_PREFIXES`` — the first keeper label in style
#: order), where the passive presence is composed too.
_MTK_ANCHORS: dict[str, dict[str, str]] = {
    "background": {"before": "relief_contour_shadow"},
    "routes": {"before": "relief_contour_multicolored_label"},
    "places": {"before": "place_peak_label_rank_3"},
    "ways": {"before": "place_peak_label_rank_3"},
}

#: The upstream reference numbers buildings: ``building_num_label`` is a
#: label below the contour labels there, so routes go under it too.
_MTK_UPSTREAM_ANCHORS: dict[str, dict[str, str]] = {
    **_MTK_ANCHORS,
    "routes": {"before": "building_num_label"},
}

PARAMETERS: list[dict[str, Any]] = [
    {
        "slug": "huts.icon_scale",
        "kind": MapParameter.Kind.number,
        "label": "Hut icon size",
        "description": "Scales the hut symbols on the map.",
        "default": 1,
        "constraints": {"min": 0.5, "max": 2, "step": 0.1},
    },
    {
        "slug": "accommodations.icon_scale",
        "kind": MapParameter.Kind.number,
        "label": "Accommodation icon size",
        "description": "Scales the accommodation symbols on the map.",
        "default": 1,
        "constraints": {"min": 0.5, "max": 2, "step": 0.1},
    },
    {
        # The one user-facing knob of the shared POI overlay template
        # (map-style-templates D3): linked by the ten full POI rows — ten
        # per-overlay controls with today's frontend — and by no subset
        # row (the subset whitelist has no multiplication).
        "slug": lib.POI_ICON_SCALE_PARAM,
        "kind": MapParameter.Kind.number,
        "label": "POI icon size",
        "description": "Scales the symbols of the POI overlays on the map.",
        "default": 1,
        "constraints": {"min": 0.5, "max": 2, "step": 0.1},
    },
    {
        "slug": "date",
        "kind": MapParameter.Kind.date,
        "label": "Availability date",
        "description": (
            "The date the availability overlay fetches data for "
            "(runtime; managed by the client)."
        ),
        "default": None,
        "constraints": None,
    },
]

ORGS = [
    {
        "slug": "swisstopo",
        "name": "swisstopo",
        "attribution": "swisstopo",
        "url": "https://www.swisstopo.admin.ch",
    },
    {
        "slug": "bafu",
        "name": "BAFU",
        "attribution": "BAFU",
        "url": "https://www.bafu.admin.ch",
    },
    {
        "slug": "openstreetmap",
        "name": "OpenStreetMap",
        "attribution": "© OpenStreetMap contributors",
        "url": "https://www.openstreetmap.org/copyright",
    },
    {
        "slug": "waymarkedtrails",
        "name": "Waymarked Trails",
        "attribution": "Waymarked Trails",
        "url": "https://hiking.waymarkedtrails.org",
    },
    {
        "slug": "maptoolkit",
        "name": "Maptoolkit",
        "attribution": "Maptoolkit",
        "url": "https://www.maptoolkit.net",
    },
    {
        "slug": "openfreemap",
        "name": "OpenFreeMap",
        "attribution": "OpenFreeMap",
        "url": "https://openfreemap.org",
    },
    {
        "slug": "maptiler",
        "name": "MapTiler",
        "attribution": "MapTiler",
        "url": "https://www.maptiler.com",
    },
    {
        "slug": "mapy",
        "name": "mapy.com",
        "attribution": "© Seznam.cz, a.s.",
        "url": "https://mapy.com",
    },
    {
        "slug": "bav",
        "name": "BAV",
        "attribution": "Bundesamt für Verkehr (BAV)",
        "url": "https://www.bav.admin.ch",
    },
    {
        "slug": "transitland",
        "name": "Transitland",
        "attribution": "Transitland · © OpenStreetMap contributors",
        "url": "https://www.transit.land",
    },
]

# CH + border strips (frontend ch-swisstopo-full bbox parity)
CH_BBOX = (5.7, 45.6, 10.9, 48.1)

# Legends per layer slug — category-driven sections or static items
# (colors/widths may hold {{parameter}} tokens). Links reuse
# external_links.ExternalLink rows (get-or-create by URL).
LEGENDS: dict[str, dict[str, Any]] = {
    "accommodations": {
        "sections": [
            {
                "title": "Accommodations",
                "description": "Accommodation types by symbol (POI database).",
                "type": "symbol_mono",
                "category": "accommodation",
            }
        ]
    },
    # The ten amenity overlays: one category-driven section each —
    # same shape as "accommodations" (the section's category is the
    # subtree group; the catalog projection carries its kind children
    # with colors, the frontend legend renders the symbols).
    **{
        spec.subtree: {
            "sections": [
                {
                    "title": spec.name,
                    "description": f"{spec.name} types by symbol (POI database).",
                    "type": "symbol_mono",
                    "category": spec.subtree,
                }
            ]
        }
        for spec in lib.AMENITY_OVERLAYS.values()
    },
    "huts": {
        "sections": [
            {
                "title": "Accommodation",
                "description": "Hut types by symbol.",
                "type": "symbol_dual",
                "category": "accommodation",
            },
            {
                "title": "Availability",
                "description": "Occupancy status per day.",
                "type": "symbol_detailed",
                "category": "availability",
            },
        ]
    },
    "transport-stops": {
        "sections": [
            {
                "title": "Transport stops",
                "description": "Stops by transit mode (Transitland).",
                "type": "symbol_mono",
                "category": "transport",
            }
        ],
        "links": [
            {
                "name": "Transitland",
                "url": "https://www.transit.land",
            },
            {
                "name": "GTFS route types",
                "url": "https://gtfs.org/documentation/schedule/reference/#routetype",
            },
        ],
    },
    "ch.swisstopo.swisstlm3d-wanderwege": {
        "sections": [
            {
                "title": "Hiking trails",
                "description": "Trail categories by difficulty.",
                "type": "line",
                "items": [
                    {"label": "Wanderweg", "color": "#fdc200"},
                    {"label": "Bergwanderweg", "color": "#ff0000"},
                    {"label": "Alpinwanderweg", "color": "#0000ff"},
                ],
            }
        ],
        "links": [
            {
                "name": "Wanderland Schweiz",
                "url": "https://www.schweizmobil.ch/de/wanderland.html",
            },
            {
                "name": "SAC scale",
                "url": "https://www.sac-cas.ch/de/huetten-und-touren/sac-tourenportal/schwierigkeitsskala/",
            },
        ],
    },
    "slopes": {
        "sections": [
            {
                "title": "Difficulty",
                "type": "line",
                "items": [
                    {"label": "Green", "color": "#4CAF50"},
                    {"label": "Blue", "color": "#2196F3"},
                    {"label": "Red", "color": "#F44336"},
                    {"label": "Black", "color": "#212121"},
                ],
            }
        ]
    },
    "ch.swisstopo.hangneigung-ueber_30": {
        "sections": [
            {
                "title": "Slope angle",
                "type": "area",
                "items": [
                    {"label": "30° - 35°", "color": "#f2e50a"},
                    {"label": "35° - 40°", "color": "#f46f24"},
                    {"label": "40° - 45°", "color": "#de055b"},
                    {"label": "> 45°", "color": "#c889bb"},
                ],
            }
        ],
        "links": [
            {
                "name": "Avalanche bulletin",
                "url": "https://www.slf.ch/de/lawinenbulletin-und-schneesituation.html",
            },
        ],
    },
    "wildruhe_und_jagdbann": {
        "sections": [
            {
                "title": "Protected areas",
                "type": "area",
                "items": [
                    {"label": "By law", "color": "#ff9b8d"},
                    {"label": "Recommended", "color": "#ffed80"},
                ],
            }
        ],
    },
    "ch.bafu.alpweiden-herdenschutzhunde": {
        "sections": [
            {
                "title": "Guard dog zones",
                "type": "area",
                "items": [{"label": "Pastures", "color": "#ffb300"}],
            }
        ],
    },
    "ch.swisstopo-karto.skitouren": {
        "links": [
            {
                "name": "Skitourenkarte",
                "url": "https://www.swisstopo.admin.ch/de/karten-daten-online/karten-geodaten/freizeitkarten/skitourenkarte.html",
            },
            {
                "name": "Avalanche bulletin",
                "url": "https://www.slf.ch/de/lawinenbulletin-und-schneesituation.html",
            },
        ]
    },
    "ch.swisstopo.schneeschuhwandern": {
        "links": [
            {
                "name": "Snowshoe trails",
                "url": "https://www.swisstopo.admin.ch/de/karten-daten-online/karten-geodaten/freizeitkarten/schneeschuhwandern.html",
            },
        ]
    },
    "mtb": {
        "links": [
            {
                "name": "Mountainbikeland",
                "url": "https://www.schweizmobil.ch/de/mountainbikeland.html",
            },
        ]
    },
    "cycling": {
        "links": [
            {"name": "Veloland", "url": "https://www.schweizmobil.ch/de/veloland.html"},
        ]
    },
}


def _opacity_param(
    slug: str, label: str, zoom_out: float, zoom_main: float, zoom_in: float
) -> dict[str, Any]:
    return {
        "slug": slug,
        "kind": MapParameter.Kind.opacity_curve,
        "label": label,
        "description": "Zoom-dependent opacity of this overlay.",
        "default": lib.opacity_levels(zoom_out, zoom_main, zoom_in),
        "constraints": {"max_stops": 12},
    }


PARAMETERS += [
    _opacity_param("hiking.opacity", "Hiking trails opacity", 0.4, 0.9, 0.7),
    _opacity_param("mtb.opacity", "MTB routes opacity", 0.6, 0.9, 0.7),
    _opacity_param("cycling.opacity", "Cycling routes opacity", 0.6, 0.9, 0.7),
    _opacity_param("slopes.opacity", "Ski slopes opacity", 0.3, 0.6, 0.3),
    _opacity_param("skitouren.opacity", "Skitour routes opacity", 0.0, 0.8, 0.3),
    _opacity_param("snowshoes.opacity", "Snowshoe routes opacity", 0.0, 0.8, 0.3),
    _opacity_param("hillslope.opacity", "Slope shading opacity", 0.1, 0.2, 0.4),
    _opacity_param("nature.opacity", "Protected areas opacity", 0.7, 0.5, 0.3),
    _opacity_param(
        "sheepdogs.opacity", "Livestock guard dog zones opacity", 0.7, 0.5, 0.3
    ),
]


def _fixture_style(name: str) -> dict[str, Any]:
    """Load an authored basemap document from ``fixtures/styles``.

    Fail fast with a named fixture — a missing/corrupt file must crash
    the seed loudly (module import), not seed a silently empty style.
    """
    path = FIXTURES / f"{name}.json"
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError) as exc:
        msg = f"fixture style {path} unreadable: {exc}"
        raise CommandError(msg) from exc


def _links_legend(
    title: str, description: str, links: list[dict[str, str]]
) -> dict[str, Any]:
    items: list[dict[str, Any]] = []
    return {
        "sections": [{"title": title, "description": description, "items": items}],
        "links": links,
    }


#: Catalog names are localized (``GET /v1/map/layers?lang=…``; bug
#: report 2026-12-31: the chips and the cluster popup said
#: "Accommodations" in the German UI). The master data is German —
#: ``LANGUAGE_CODE`` is the language of the base ``name`` column
#: project-wide — so every overlay and basemap entry in ``LAYERS`` carries
#: its German name as ``name`` and the other languages as ``i18n``
#: (``name_en`` / ``name_fr`` / ``name_it``: the modeltrans ``name_i18n``
#: translations, served for the request's ``lang``; a row without one
#: serves the base name). A ``name_de`` key would never be read — the
#: German belongs in the base column. The English names are those the
#: seed wrote before; descriptions stay English for every language (their
#: texts mix user copy with implementation notes and need an editorial
#: pass, not a literal translation). Where the frontend ships its own
#: label for a slug (``overlays.<slug>.label`` — today huts, mtb,
#: cycling), the wording matches it, so dropping that override changes
#: nothing visible.
#:
#: The ten POI overlays are generated from ``seed_lib.AMENITY_OVERLAYS``:
#: their English name is ``AmenityOverlaySpec.name`` (it also words the
#: filter label and the legend section); their German, French and Italian
#: names live here.
AMENITY_NAMES: dict[str, dict[str, str]] = {
    "restaurant": {"de": "Restaurants", "fr": "Restaurants", "it": "Ristoranti"},
    "health_and_emergency": {
        "de": "Gesundheit & Notfall",
        "fr": "Santé & urgences",
        "it": "Salute & emergenze",
    },
    "outdoor_services": {
        "de": "Outdoor-Dienste",
        "fr": "Services plein air",
        "it": "Servizi outdoor",
    },
    "groceries": {
        "de": "Lebensmittel",
        "fr": "Alimentation",
        "it": "Alimentari",
    },
    "shopping": {"de": "Einkaufen", "fr": "Shopping", "it": "Shopping"},
    "tourism": {"de": "Tourismus", "fr": "Tourisme", "it": "Turismo"},
    "services": {"de": "Dienstleistungen", "fr": "Services", "it": "Servizi"},
    "finance": {"de": "Finanzen", "fr": "Finances", "it": "Finanze"},
    "utilities": {
        "de": "Versorgung",
        "fr": "Équipements",
        "it": "Servizi pubblici",
    },
    "automotive": {
        "de": "Auto & Verkehr",
        "fr": "Auto & trafic",
        "it": "Auto e traffico",
    },
}


def _amenity_overlay_layers() -> list[dict[str, Any]]:
    """Catalog entries for the amenity overlay family (importance-banded).

    One entry per subtree spec in ``seed_lib.AMENITY_OVERLAYS`` — the
    accommodations overlay's shape (full + subset twin, subtree category
    filter/legend links, NO client-side clustering hint: the geoplaces
    function clusters server-side). Both rows BIND the shared
    ``poi-overlay`` template of their profile (openspec
    map-style-templates) and carry no inline document: the group's
    values are data (``style_bindings``, from ``seed_lib.POI_BINDINGS``),
    the floor stays the row's ``min_zoom``. The full row links the shared
    ``poi.icon_scale`` knob; the subset twin links nothing — its
    icon-size ladder is baked (the whitelist has no multiplication).
    Slot ``places``: symbols, stacked with huts, accommodations and the
    transport stops above the route lines.
    """
    entries: list[dict[str, Any]] = []
    for spec in lib.AMENITY_OVERLAYS.values():
        source_id = f"wd-{spec.subtree}"
        names = AMENITY_NAMES[spec.subtree]
        entries.append(
            {
                "slug": spec.subtree,
                "role": MapLayer.Role.overlay,
                "name": names["de"],
                "i18n": {
                    "name_en": spec.name,
                    "name_fr": names["fr"],
                    "name_it": names["it"],
                },
                "description": spec.description,
                "slot": "places",
                "order": spec.order,
                "min_zoom": spec.min_zoom,
                "style_template": lib.POI_OVERLAY_TEMPLATE,
                "style_bindings": lib.poi_bindings(spec.subtree),
                "parameters": {lib.POI_ICON_SCALE_PARAM: None},
                "variants": [
                    {
                        "profile": MapLayer.Profile.subset,
                        "style_template": lib.POI_OVERLAY_TEMPLATE,
                        "style_bindings": lib.poi_bindings(
                            spec.subtree, MapLayer.Profile.subset
                        ),
                        "parameters": {},
                    }
                ],
                "attributions": [],
                "categories": [
                    {"slug": spec.subtree, "use": "filter"},
                    {"slug": spec.subtree, "use": "legend"},
                ],
                "config": {
                    "filters": [
                        {
                            "id": f"{spec.subtree}Types",
                            "label": f"{spec.name} types",
                            "type": "multi-select",
                            # dot-notation: bare subtree slugs can be
                            # ambiguous (three 'restaurant' categories exist)
                            # and the categories list API 400s on ambiguity
                            "category": f"amenity.{spec.subtree}",
                            "defaultValue": [],
                            "mapLayers": [
                                f"{source_id}-clusters",
                                f"{source_id}-selected",
                                # the hover plate follows its icons under
                                # the filter: the frontend REPLACES the
                                # filter of every listed layer (and
                                # writes null on "select all"), so an
                                # unlisted plate kept the authored one — a
                                # hidden-type place showed a plate on
                                # hover and stayed tappable (owner
                                # 2026-12-25)
                                f"{source_id}-hover",
                                source_id,
                            ],
                            "mapProperty": "category_identifier",
                            "filterExpression": "in",
                        }
                    ],
                    # NOTE: no config.clustering hint — SERVER-side
                    # clustering (count>1 features from the geoplaces
                    # function); a client-side hint would double-cluster.
                },
            }
        )
    return entries


def _poi_presence_layers() -> list[dict[str, Any]]:
    """The POI families' passive basemap presence rows (openspec
    map-style-templates D5; owner decision 2026-12-08: tier A; owner
    decision 2026-12-27: "Most or even all should have a presence layer.
    No conflicts." — every family).

    One ``role=presence`` row per family, BINDING the shared
    ``poi-presence`` template (full profile only — the block carries SDF
    halo paints and ``symbol-sort-key``) with the family as an explicit
    binding. The row's ``min_zoom`` is the primary band's icon floor; the
    bands' gates, placements and label zooms are bindings
    (:func:`seed_lib.poi_presence_bindings`, owner 2026-12-24: zoomed-in
    only, importance-gated, collision-aware). The seven low-tier families
    ride the MINOR band by rule (:func:`seed_lib.low_tier_presence`): the
    overlay's band one zoom later, never named, below the street labels,
    an empty main band (row ``min_zoom`` = the never-reached zoom).
    Composed into the wodore vector basemaps through their explicit
    ``presence_layers`` lists. A COORDINATED release with the frontend,
    which must list each family in ``PRESENCE_FAMILIES`` and in the
    amenity selection entry before or with these rows.
    """
    entries: list[dict[str, Any]] = []
    for family in lib.POI_PRESENCE_FAMILIES:
        spec = lib.AMENITY_OVERLAYS[family]
        presence = lib.POI_PRESENCE_SPECS[family]
        entries.append(
            {
                "slug": f"{family}-presence",
                "role": MapLayer.Role.presence,
                "name": f"{spec.name} (basemap presence)",
                "description": _poi_presence_description(family, spec.name, presence),
                "min_zoom": lib.poi_presence_floor(family),
                "style_template": lib.POI_PRESENCE_TEMPLATE,
                "style_bindings": lib.poi_presence_bindings(family),
                "attributions": ["openstreetmap"],
            }
        )
    return entries


def _band_description(band: lib.PresenceBand, what: str) -> str:
    where = (
        "above the street labels"
        if band.placement == lib.PLACEMENT_KEEPER_BAND
        else "below the street labels"
    )
    gate = (
        "importance-gated ("
        + ", ".join(f"z{zoom} ≥ {threshold}" for zoom, threshold in band.gate)
        + ")"
        if band.gate
        else "ungated"
    )
    names = (
        "never named"
        if band.label_min_zoom >= lib.NO_LABEL_ZOOM
        else f"names from z{band.label_min_zoom}"
    )
    return f"{what} from z{band.min_zoom} ({gate}), {names}, {where}"


def _poi_presence_description(
    family: str, name: str, presence: lib.PresenceSpec
) -> str:
    parts = []
    if not presence.primary.match_nothing:
        parts.append(
            _band_description(presence.primary, "mono icons in category colors")
        )
    if presence.minor is not None:
        kinds = (
            ", ".join(kind.rsplit(".", 1)[-1] for kind in (presence.minor.kinds or ()))
            or "the family's other kinds"
        )
        what = (
            "mono icons in category colors" if presence.primary.match_nothing else kinds
        )
        parts.append(_band_description(presence.minor, what))
    return (
        f"Passive basemap presence of the {name.lower()} overlay: "
        + "; ".join(parts)
        + " — collision-aware (the least important place yields first). "
        "No slot: the block is composed into the vector basemaps, each "
        "band in its tier."
    )


#: Presence rows composed into the three wodore vector basemaps. The
#: SERVE order of the blocks is the explicit ``seed_lib.PRESENCE_SERVE_ORDER``
#: (the cross-family collision priority), not this list's.
WODORE_PRESENCE_LAYERS: list[str] = [
    "transport-stops-presence",
    "accommodations-presence",
    *(f"{family}-presence" for family in lib.POI_PRESENCE_FAMILIES),
]


def _style_templates() -> list[dict[str, Any]]:
    """The style templates the seed owns — upserted BEFORE the layer rows
    that bind them (openspec map-style-templates D1/D7).

    Documents and binding schemas are code-side in ``seed_lib`` (pure,
    no database — the CI dump and the parity test bind the same
    templates); the rules ``version`` and the admin labels live here
    like on any other seeded row: ``full`` records the style-spec release
    the CI validates against, ``subset`` the whitelist revision.
    """
    return [
        {
            "slug": lib.POI_OVERLAY_TEMPLATE,
            "profile": MapLayer.Profile.full,
            "name": "POI overlays",
            "description": (
                "Shared grammar of the ten geoplaces POI overlays (full "
                "profile): server-clustered MLT tiles, SDF mono icons tinted "
                "by category color, selection plate and labels. Bound per "
                "group — category tree, sprite pack, icon root and the band "
                "zooms are bindings; the icon-size ladder carries the "
                "poi.icon_scale knob."
            ),
            "version": STYLE_SPEC_VERSION,
            "styl_ignored_rules": None,
        },
        {
            "slug": lib.POI_OVERLAY_TEMPLATE,
            "profile": MapLayer.Profile.subset,
            "name": "POI overlays (subset)",
            "description": (
                "The Leaflet-class twin of the POI overlay grammar: static "
                "sprite icons, baked icon-size ladders, no text. Bound per "
                "group like the full template."
            ),
            "version": SUBSET_REVISION,
            "styl_ignored_rules": None,
        },
        {
            "slug": lib.POI_PRESENCE_TEMPLATE,
            "profile": MapLayer.Profile.full,
            "name": "POI basemap presence",
            "description": (
                "The POI families' passive basemap presence: selection plate, "
                "collision-aware mono SDF icons in the category color with "
                "their names (zoom × importance-gated, importance-sorted) — "
                "the primary band composed below the keeper-label band, the "
                "minor band below the street labels. Bound per family."
            ),
            "version": STYLE_SPEC_VERSION,
            "styl_ignored_rules": None,
        },
    ]


def _template_definitions() -> list[dict[str, Any]]:
    """``_style_templates`` resolved with the code-side document and
    binding schema of each ``(slug, profile)`` — fails fast, naming the
    template, when the seed references one ``seed_lib`` does not define."""
    definitions: list[dict[str, Any]] = []
    for definition in _style_templates():
        key = (definition["slug"], definition["profile"])
        if key not in lib.STYLE_TEMPLATES or key not in lib.STYLE_TEMPLATE_SCHEMAS:
            msg = (
                f"style template {key[0]!r} [{key[1]}] has no document/schema in "
                "seed_lib.STYLE_TEMPLATES / STYLE_TEMPLATE_SCHEMAS"
            )
            raise CommandError(msg)
        definitions.append(
            {
                **definition,
                "document": lib.STYLE_TEMPLATES[key],
                "bindings_schema": lib.STYLE_TEMPLATE_SCHEMAS[key],
            }
        )
    return definitions


#: The seed's style template definitions with their documents.
STYLE_TEMPLATES: list[dict[str, Any]] = _template_definitions()


LAYERS: list[dict[str, Any]] = [
    # ── Overlays ──────────────────────────────────────────────────────
    {
        "slug": "huts",
        "role": MapLayer.Role.overlay,
        "name": "Hütten",
        "i18n": {"name_en": "Huts", "name_fr": "Cabanes", "name_it": "Rifugi"},
        "description": (
            "Mountain huts and bivouacs with type symbols and bed "
            "availability per day (one overlay, both sources — frontend "
            "hutsStyle parity)."
        ),
        # Point/symbol overlays: slot ``places`` — above the route lines,
        # at the label band (see SLOTS).
        "slot": "places",
        "order": 0,
        "min_zoom": 5,
        "style": lib.HUTS_STYLE,
        "parameters": {"huts.icon_scale": None, "date": None},
        "variants": [
            # Subset twin for the Leaflet fallback (menu-toggleable there
            # instead of the fallback's own always-on rendering): the
            # availability disc (wd-huts-occupation) plus a trimmed
            # wd-huts symbol — the day-strip columns and the
            # feature-state selection circle are outside subset v0.1
            # (see seed_lib._huts_style_subset for the layer-by-layer
            # rationale). config (filters + clustering) is slug-level and
            # rides both rows; parameters sync per row, so the {{date}}
            # token in the wd-bookings tiles stays resolvable.
            {
                "profile": MapLayer.Profile.subset,
                "version": SUBSET_REVISION,
                "style": lib.HUTS_STYLE_SUBSET,
                # Variant parameters REPLACE the parent list (see
                # _seed_layer): the twin drops the inert icon-scale slider
                # (its baked icon-size ladder never reads the token) but
                # keeps {{date}} for the wd-bookings tile template.
                "parameters": {"date": None},
            }
        ],
        "attributions": [],
        "categories": [
            {"slug": "accommodation", "use": "filter"},
            {"slug": "accommodation", "use": "legend"},
            {"slug": "availability", "use": "legend"},
        ],
        "config": {
            "filters": [
                {
                    "id": "hutTypes",
                    "label": "Accommodation types",
                    "type": "multi-select",
                    "category": "accommodation",
                    "defaultValue": [],
                    "mapLayers": [
                        "wd-huts",
                        "wd-huts-selected",
                        "wd-huts-occupation",
                        "wd-huts-occupation-day0",
                        "wd-huts-occupation-day1",
                        "wd-huts-occupation-day2",
                        "wd-huts-occupation-day3",
                    ],
                    "mapProperty": "type_standard_identifier",
                    "filterExpression": "in",
                }
            ],
            # Clustering rendering hint (style-profiles-subset D5): never
            # inside the style document (MapLibre allows ``cluster`` only
            # on geojson sources) — one config serves client-side
            # clustering today and precomputed DB clusters later. Features
            # lacking ``groupByProperty`` form one null bucket.
            "clustering": {
                "enabled": True,
                "source": "wd-huts",
                "groupByProperty": "type_standard_slug",
                "radius": 48,
                "maxZoom": 10,
                "bubble": {
                    "colorProperty": "type_standard_color",
                    "iconProperty": "type_standard_identifier",
                    "countProperty": "point_count",
                },
            },
        },
        "interaction": {
            "click": {"layers": ["wd-huts"], "behavior": "hut-detail", "min_zoom": 8}
        },
    },
    {
        "slug": "accommodations",
        "role": MapLayer.Role.overlay,
        "name": "Unterkünfte",
        "i18n": {
            "name_en": "Accommodations",
            "name_fr": "Hébergements",
            "name_it": "Alloggi",
        },
        "description": (
            "Hotels, hostels, campsites and huts from the POI database "
            "(geoplaces vector tiles, server-clustered at low zooms, "
            "served as MLT through Martin) — first overlay of the geoplaces "
            "family, the other POI groups follow the same pattern."
        ),
        "slot": "places",
        "order": 1,
        "min_zoom": 5,
        "style": lib.ACCOMMODATIONS_STYLE,
        "parameters": {"accommodations.icon_scale": None},
        "variants": [
            # Subset twin for the Leaflet fallback: cluster bubbles +
            # tinted fallback icons, no count labels/text (see
            # seed_lib._accommodations_style_subset for the surgery
            # rationale — huts-twin pattern).
            {
                "profile": MapLayer.Profile.subset,
                "version": SUBSET_REVISION,
                "style": lib.ACCOMMODATIONS_STYLE_SUBSET,
                # Variant parameters REPLACE the parent list: the twin's
                # baked icon-size ladder never reads the icon_scale token.
                "parameters": {},
            }
        ],
        "attributions": [],
        "categories": [
            {"slug": "accommodation", "use": "filter"},
            {"slug": "accommodation", "use": "legend"},
        ],
        "config": {
            "filters": [
                {
                    "id": "accommodationTypes",
                    "label": "Accommodation types",
                    "type": "multi-select",
                    "category": "accommodation",
                    "defaultValue": [],
                    "mapLayers": [
                        "wd-accommodations-clusters",
                        "wd-accommodations-selected",
                        # the hover plate follows its icons under the filter
                        # (the frontend replaces every listed layer's
                        # filter — same reason as the POI overlays)
                        "wd-accommodations-hover",
                        "wd-accommodations",
                    ],
                    # Option values are the category identifiers
                    # ("accommodation.hut", …) — same shape as the huts
                    # overlay's type filter.
                    "mapProperty": "category_identifier",
                    "filterExpression": "in",
                }
            ],
            # NOTE: no config.clustering hint — the clustering is
            # SERVER-side (the geoplaces function source emits count>1
            # cluster features); a client-side hint would double-cluster.
        },
    },
    # The remaining amenity overlays (restaurant, tourism, utilities, …
    # importance-banded — one entry per seed_lib.AMENITY_OVERLAYS spec;
    # catalog order sorts them after the hand-curated overlays).
    *_amenity_overlay_layers(),
    {
        "slug": "transport-stops",
        "role": MapLayer.Role.overlay,
        "name": "Öffentlicher Verkehr",
        "i18n": {
            "name_en": "Public transport stops",
            "name_fr": "Transports publics",
            "name_it": "Trasporto pubblico",
        },
        "description": (
            "Train, bus, tram, metro and ferry stops (Transitland vector "
            "tiles, served as MLT through Martin)."
        ),
        "slot": "places",
        "order": 2,
        "min_zoom": 11,
        # FULL row + subset twin (accommodations pattern, owner
        # decision 2026-11-15): the full document is the hut-style
        # look — SDF mono icons tinted by the stop's mode color with
        # the white halo ladder, hover halo recolor, selected plate +
        # ring (feature-state is subset-forbidden, hence the twin).
        # The subset twin is the previous single document: plain
        # sprite icons, no halo/hover — Leaflet-renderable.
        "style": lib.TRANSPORT_STYLE,
        "variants": [
            {
                "profile": MapLayer.Profile.subset,
                "version": SUBSET_REVISION,
                "style": lib.TRANSPORT_STYLE_SUBSET,
            }
        ],
        "attributions": ["transitland", "openstreetmap"],
        "categories": [
            {"slug": "transport", "use": "filter"},
            {"slug": "transport", "use": "legend"},
        ],
        "config": {
            "filters": [
                {
                    "id": "transportTypes",
                    "label": "Transit modes",
                    "type": "multi-select",
                    "category": "map.transport",
                    "defaultValue": [],
                    "mapLayers": ["transport-stops"],
                    "filterExpression": "in",
                }
            ]
        },
    },
    {
        # ── PRESENCE row: the transport family's passive basemap
        # presence (composed by basemap_composition() at serve time;
        # layer ids carry the always-replace namespace the frontend
        # hides while the interactive overlay is on).
        "slug": "transport-stops-presence",
        "role": MapLayer.Role.presence,
        "name": "Transport stops (basemap presence)",
        "description": (
            "Passive basemap presence of the transport overlay: stations "
            "as collision-aware mono icons in mode colors, banded by mode "
            "(rail/metro and lifts z12, ferry z13, tram z14, bus z15) with "
            "rail names from z13 and the others from z16 — directly below "
            "the major labels: minor labels yield to the icons, the major "
            "ones stay on top; standalone bus stops from z16 below the street "
            "labels. No slot: a presence always takes the keeper-band "
            "placement."
        ),
        "min_zoom": lib.TRANSPORT_PRESENCE_STATION_FLOOR,
        "style": lib.transport_presence_style(),
        "attributions": ["transitland", "openstreetmap"],
    },
    {
        "slug": "accommodations-presence",
        "role": MapLayer.Role.presence,
        "name": "Accommodations (basemap presence)",
        "description": (
            "Passive basemap presence of the accommodations overlay: "
            "collision-aware mono icons in category colors from z14, "
            "names from z16, directly below the major labels."
        ),
        "min_zoom": lib.ACCOMMODATIONS_PRESENCE_FLOOR,
        "style": lib.accommodations_presence_style(),
        "attributions": ["openstreetmap"],
    },
    # The POI families' passive presence (restaurant, health_and_emergency,
    # outdoor_services — owner decision 2026-12-08): template-bound rows,
    # the same grammar as the accommodations presence (D5).
    *_poi_presence_layers(),
    {
        "slug": "ch.swisstopo.swisstlm3d-wanderwege",
        "role": MapLayer.Role.overlay,
        "name": "Wanderwege",
        "i18n": {
            "name_en": "Hiking trails",
            "name_fr": "Sentiers de randonnée",
            "name_it": "Sentieri escursionistici",
        },
        "description": "Swiss hiking trail network (swisstopo).",
        "categories": [{"slug": "hiking_trails", "use": "primary"}],
        "icon_badge": "ch",
        # Line overlays: slot ``routes`` — above the basemap's road
        # network, under every label and under the ``places`` symbols.
        "slot": "routes",
        "order": 3,
        "style": lib.swisstopo_overlay_style(
            "ch.swisstopo.swisstlm3d-wanderwege",
            "ch.swisstopo.swisstlm3d-wanderwege",
            opacity_token="hiking.opacity",
        ),
        "profile": MapLayer.Profile.subset,
        "version": SUBSET_REVISION,
        "parameters": {"hiking.opacity": None},
        "attributions": ["swisstopo"],
        "config": _links_legend(
            "Hiking trails",
            "Trail categories by difficulty.",
            [
                {
                    "name": "Wanderland Schweiz",
                    "url": "https://www.schweizmobil.ch/de/wanderland.html",
                },
                {
                    "name": "SAC scale",
                    "url": "https://www.sac-cas.ch/de/huetten-und-touren/sac-tourenportal/schwierigkeitsskala/",
                },
            ],
        ),
    },
    {
        "slug": "mtb",
        "role": MapLayer.Role.overlay,
        "name": "Mountainbike",
        "i18n": {
            "name_en": "Mountain bike routes",
            "name_fr": "VTT",
            "name_it": "Mountain bike",
        },
        "description": "MTB routes (Waymarked Trails).",
        "categories": [{"slug": "mtb", "use": "primary"}],
        "slot": "routes",
        "order": 4,
        "style": lib.raster_style(
            "mtb", lib.waymarkedtrails_urls("mtb"), opacity_token="mtb.opacity"
        ),
        "profile": MapLayer.Profile.subset,
        "version": SUBSET_REVISION,
        "parameters": {"mtb.opacity": None},
        "attributions": ["openstreetmap", "waymarkedtrails"],
    },
    {
        "slug": "cycling",
        "role": MapLayer.Role.overlay,
        "name": "Fahrrad",
        "i18n": {
            "name_en": "Cycling routes",
            "name_fr": "Vélo",
            "name_it": "Bicicletta",
        },
        "description": "Cycling routes (Waymarked Trails).",
        "categories": [{"slug": "cycling", "use": "primary"}],
        "slot": "routes",
        "order": 5,
        "style": lib.raster_style(
            "cycling",
            lib.waymarkedtrails_urls("cycling"),
            opacity_token="cycling.opacity",
        ),
        "profile": MapLayer.Profile.subset,
        "version": SUBSET_REVISION,
        "parameters": {"cycling.opacity": None},
        "attributions": ["openstreetmap", "waymarkedtrails"],
    },
    {
        "slug": "slopes",
        "role": MapLayer.Role.overlay,
        "name": "Skipisten",
        "i18n": {
            "name_en": "Ski slopes",
            "name_fr": "Pistes de ski",
            "name_it": "Piste da sci",
        },
        "description": "Ski slopes by difficulty (Waymarked Trails).",
        "categories": [{"slug": "ski_slopes", "use": "primary"}],
        "slot": "routes",
        "order": 6,
        "min_zoom": 8,
        "style": lib.raster_style(
            "slopes",
            lib.waymarkedtrails_urls("slopes"),
            min_zoom=8,
            opacity_token="slopes.opacity",
        ),
        "profile": MapLayer.Profile.subset,
        "version": SUBSET_REVISION,
        "parameters": {"slopes.opacity": None},
        "attributions": ["openstreetmap", "waymarkedtrails"],
    },
    {
        "slug": "ch.swisstopo-karto.skitouren",
        "role": MapLayer.Role.overlay,
        "name": "Skitouren",
        "i18n": {
            "name_en": "Skitour routes",
            "name_fr": "Ski de randonnée",
            "name_it": "Sci alpinismo",
        },
        "description": "Skitour routes (swisstopo skitourenkarte).",
        "categories": [{"slug": "ski_tours", "use": "primary"}],
        "icon_badge": "ch",
        "slot": "routes",
        "order": 7,
        "min_zoom": 8,
        "style": lib.swisstopo_overlay_style(
            "ch.swisstopo-karto.skitouren",
            "ch.swisstopo-karto.skitouren",
            opacity_token="skitouren.opacity",
            min_zoom=8,
        ),
        "profile": MapLayer.Profile.subset,
        "version": SUBSET_REVISION,
        "parameters": {"skitouren.opacity": None},
        "attributions": ["swisstopo"],
    },
    {
        "slug": "ch.swisstopo.schneeschuhwandern",
        "role": MapLayer.Role.overlay,
        "name": "Schneeschuhtouren",
        "i18n": {
            "name_en": "Snowshoe routes",
            "name_fr": "Raquettes",
            "name_it": "Ciaspole",
        },
        "description": "Snowshoe trails (swisstopo).",
        "categories": [{"slug": "snowshoe_tours", "use": "primary"}],
        "icon_badge": "ch",
        "slot": "routes",
        "order": 8,
        "min_zoom": 8,
        "style": lib.swisstopo_overlay_style(
            "ch.swisstopo.schneeschuhwandern",
            "ch.swisstopo.schneeschuhwandern",
            opacity_token="snowshoes.opacity",
            min_zoom=8,
        ),
        "profile": MapLayer.Profile.subset,
        "version": SUBSET_REVISION,
        "parameters": {"snowshoes.opacity": None},
        "attributions": ["swisstopo"],
    },
    {
        "slug": "ch.swisstopo.hangneigung-ueber_30",
        "role": MapLayer.Role.overlay,
        "name": "Steilhänge (ab 30°)",
        "i18n": {
            "name_en": "Steep slopes (30°+)",
            "name_fr": "Pentes raides (dès 30°)",
            "name_it": "Pendii ripidi (da 30°)",
        },
        "description": "Slope angles above 30° (swisstopo).",
        "categories": [{"slug": "steep_terrain", "use": "primary"}],
        "icon_badge": "ch",
        "slot": "background",
        "order": 9,
        "min_zoom": 10,
        "style": lib.swisstopo_overlay_style(
            "ch.swisstopo.hangneigung-ueber_30",
            "ch.swisstopo.hangneigung-ueber_30",
            opacity_token="hillslope.opacity",
            min_zoom=10,
        ),
        "profile": MapLayer.Profile.subset,
        "version": SUBSET_REVISION,
        "parameters": {"hillslope.opacity": None},
        "attributions": ["swisstopo"],
    },
    {
        "slug": "wildruhe_und_jagdbann",
        "role": MapLayer.Role.overlay,
        "name": "Naturschutz",
        "i18n": {
            "name_en": "Protected nature areas",
            "name_fr": "Protection de la nature",
            "name_it": "Protezione della natura",
        },
        "description": "Wildlife reserves and hunting bans (BAFU).",
        "categories": [{"slug": "wildlife_protection", "use": "primary"}],
        "icon_badge": "ch",
        "slot": "background",
        "order": 10,
        "style": lib.swisstopo_overlay_style(
            "wildruhe_und_jagdbann",
            [
                "ch.bafu.wrz-wildruhezonen_portal",
                "ch.bafu.wrz-jagdbanngebiete_select",
            ],
            opacity_token="nature.opacity",
        ),
        "profile": MapLayer.Profile.subset,
        "version": SUBSET_REVISION,
        "parameters": {"nature.opacity": None},
        "attributions": ["bafu", "swisstopo"],
    },
    {
        "slug": "ch.bafu.alpweiden-herdenschutzhunde",
        "role": MapLayer.Role.overlay,
        "name": "Herdenschutzhunde",
        "i18n": {
            "name_en": "Livestock guard dogs",
            "name_fr": "Chiens de garde",
            "name_it": "Cani da protezione",
        },
        "description": "Pastures with livestock guard dogs (BAFU).",
        "categories": [{"slug": "alpine_pastures", "use": "primary"}],
        "icon_badge": "ch",
        "slot": "background",
        "order": 11,
        "style": lib.swisstopo_overlay_style(
            "ch.bafu.alpweiden-herdenschutzhunde",
            "ch.bafu.alpweiden-herdenschutzhunde",
            opacity_token="sheepdogs.opacity",
        ),
        "profile": MapLayer.Profile.subset,
        "version": SUBSET_REVISION,
        "parameters": {"sheepdogs.opacity": None},
        "attributions": ["bafu", "swisstopo"],
    },
    # ── Basemaps ──────────────────────────────────────────────────────
    # Picker visibility (frontend parity): only product basemaps carry
    # show=True — internal variants (hill A/B, upstream reference) and
    # automatic fallbacks stay hidden but active (fallback chains and
    # saved selections keep resolving). Order drives the picker sort.
    {
        "slug": "wd-outdoor-base-mtk-hill",
        "presence_layers": list(WODORE_PRESENCE_LAYERS),
        "role": MapLayer.Role.basemap,
        "name": "Wodore Outdoor",
        "i18n": {
            "name_en": "Wodore Outdoor",
            "name_fr": "Wodore Plein air",
            "name_it": "Wodore Outdoor",
        },
        "description": (
            "Outdoor basemap with client-side raster-dem relief "
            "(higher-res in CH; heavier on the GPU)."
        ),
        "spec": MapLayer.Spec.high,
        "is_default": True,  # the frontend's default basemap (PR #292 seed)
        "order": 0,  # the product slot (plain non-hill pair retired)
        "show": True,
        "style": _fixture_style("wd-outdoor-base-mtk-hill"),
        "styl_ignored_rules": ["*"],  # external-derived: styl skips wholesale
        # One anchor per slot (see ``_MTK_ANCHORS``): interactive
        # overlays insert at these; the passive presence does not use
        # them — it is composed directly below the keeper-label band.
        "anchors": dict(_MTK_ANCHORS),
        "attributions": ["maptoolkit"],
    },
    {
        # A/B pair of the product basemap: identical style except the
        # hillshading — martin server-baked raster (AWS normals) instead
        # of the client GPU hillshade. Hidden from the picker (show=False)
        # but active: mapcompare + fallback chains resolve it. Re-added
        # for the hillshade A/B decision (PR #375 lane).
        "slug": "wd-outdoor-base-mtk",
        "presence_layers": list(WODORE_PRESENCE_LAYERS),
        "role": MapLayer.Role.basemap,
        "name": "Wodore Outdoor (Server-Relief)",
        "i18n": {
            "name_en": "Wodore Outdoor (server relief)",
            "name_fr": "Wodore Plein air (relief serveur)",
            "name_it": "Wodore Outdoor (rilievo server)",
        },
        "description": (
            "Outdoor basemap with the martin server-baked hillshade "
            "(lighter on the client, coarser source DEM)."
        ),
        "spec": MapLayer.Spec.high,
        "order": 1,
        "show": False,  # A/B variant — not a picker product
        "style": _fixture_style("wd-outdoor-base-mtk"),
        "styl_ignored_rules": ["*"],  # external-derived: styl skips wholesale
        "anchors": dict(_MTK_ANCHORS),
        "attributions": ["maptoolkit"],
    },
    {
        "slug": "wd-outdoor-base-ofm-hill",
        "presence_layers": list(WODORE_PRESENCE_LAYERS),
        "role": MapLayer.Role.basemap,
        "name": "Wodore Outdoor (OpenFreeMap, Client-Relief)",
        "i18n": {
            "name_en": "Wodore Outdoor (OpenFreeMap, client relief)",
            "name_fr": "Wodore Plein air (OpenFreeMap, relief client)",
            "name_it": "Wodore Outdoor (OpenFreeMap, rilievo client)",
        },
        "description": "OpenFreeMap fallback with the original client hillshade.",
        "spec": MapLayer.Spec.high,
        "order": 7,
        "show": False,  # A/B variant of the hidden fallback
        "style": _fixture_style("wd-outdoor-base-ofm-hill"),
        "styl_ignored_rules": ["*"],  # external-derived: styl skips wholesale
        # Areas above the water fill and under the relief; routes above
        # roads and bridges, under the street names (PR #508's anchor,
        # kept); icons at the keeper band — the fixture moved the four
        # peak layers up next to the village/city labels, and
        # ``peak-rank1`` is the first of them in style order.
        "anchors": {
            "background": {"before": "hillshade"},
            "routes": {"before": "highway-name-path"},
            "places": {"before": "peak-rank1"},
            "ways": {"before": "peak-rank1"},
        },
        "attributions": ["openfreemap"],
    },
    {
        "slug": "mtk-outdoor",
        "role": MapLayer.Role.basemap,
        "name": "Maptoolkit Outdoor (Original)",
        "i18n": {
            "name_en": "Maptoolkit Outdoor (upstream)",
            "name_fr": "Maptoolkit Plein air (original)",
            "name_it": "Maptoolkit Outdoor (originale)",
        },
        "description": (
            "Original upstream Maptoolkit outdoor style with client-side "
            "relief (raster-dem + bathymetry + AO passes)."
        ),
        "spec": MapLayer.Spec.high,
        "order": 8,
        "show": False,  # upstream visual reference, not shipped
        "style": _fixture_style("mtk-outdoor"),
        "styl_ignored_rules": ["*"],  # external-derived: styl skips wholesale
        "anchors": dict(_MTK_UPSTREAM_ANCHORS),
        "attributions": ["maptoolkit"],
    },
    {
        "slug": "world-topo",
        "role": MapLayer.Role.basemap,
        "name": "Welt Topo",
        "i18n": {
            "name_en": "World Topo",
            "name_fr": "Topo monde",
            "name_it": "Topo mondo",
        },
        "description": "Worldwide topo raster (mapproxy world_topo facade, caps at z16).",
        "spec": MapLayer.Spec.high,
        "order": 1,
        "style": _fixture_style("world-topo"),
        "profile": MapLayer.Profile.subset,
        "version": SUBSET_REVISION,
        # A raster basemap anchors nothing: there is no basemap layer to
        # render below — overlays stack on top of it in slot order.
        "anchors": None,
        "attributions": ["openstreetmap"],
    },
    {
        "slug": "world-satellite-hybrid",
        "role": MapLayer.Role.basemap,
        "name": "Satellit (hybrid)",
        "i18n": {
            "name_en": "Satellite (hybrid)",
            "name_fr": "Satellite (hybride)",
            "name_it": "Satellite (ibrido)",
        },
        "description": (
            "Aerial imagery with street/place overlay (mapproxy "
            "world_satellite + OpenFreeMap vector)."
        ),
        "spec": MapLayer.Spec.high,
        "order": 2,
        "style": _fixture_style("world-satellite-hybrid"),
        "styl_ignored_rules": ["*"],  # external-derived: styl skips wholesale
        # Imagery, then the street overlay (1–24), then the labels
        # (25–35): areas above the imagery, routes above the streets and
        # under every label, icons under every place label.
        "anchors": {
            "background": {"before": "road_motorway_link_casing"},
            "routes": {"before": "waterway_line_label"},
            "places": {"before": "label_country_3"},
            "ways": {"before": "label_country_3"},
        },
        "attributions": ["openstreetmap", "openfreemap"],
    },
    {
        "slug": "ch-swisstopo-light",
        "role": MapLayer.Role.basemap,
        "name": "Schweiz Topo Light",
        "i18n": {
            "name_en": "Swiss light basemap",
            "name_fr": "Suisse Topo Light",
            "name_it": "Svizzera Topo Light",
        },
        "description": "swisstopo vector light basemap.",
        "spec": MapLayer.Spec.high,
        "order": 9,
        "show": False,  # replaced by wd-outdoor-base-mtk as THE vector map
        "style_url": (
            "https://vectortiles.geo.admin.ch/styles/"
            "ch.swisstopo.lightbasemap.vt/style.json"
        ),
        # Upstream layer ids (``fixtures/style_layers/ch-swisstopo-light.json``
        # — the seed cannot fetch the style; the test suite checks the
        # anchors against that snapshot). The two ids this row carried
        # before ("Other place labels", "Building line") exist in no
        # released style: an anchor the style lacks drops the slot to the
        # top of the map. Areas above the terrain and land-use fills and
        # under the transport network; routes under every label (the
        # contour labels come first); icons under the place labels.
        "anchors": {
            "background": {"before": "tunnel_public_transport"},
            "routes": {"before": "contour_line_pt"},
            "places": {"before": "place_other"},
            "ways": {"before": "place_other"},
        },
        "variants": [
            {
                "spec": MapLayer.Spec.low,
                "style": lib.osm_raster_style(),
                "styl_ignored_rules": ["*"],  # external-derived (variant-level)
                # a raster twin anchors nothing (see world-topo)
                "anchors": None,
            }
        ],
        "attributions": ["swisstopo", "openstreetmap"],
    },
    {
        "slug": "ch-swisstopo-full",
        "role": MapLayer.Role.basemap,
        "name": "Schweiz Topo Raster",
        "i18n": {
            "name_en": "Swiss raster map",
            "name_fr": "Suisse Topo Raster",
            "name_it": "Svizzera Topo Raster",
        },
        "description": "swisstopo pixelkarte (CH coverage).",
        "spec": MapLayer.Spec.medium,
        "order": 3,
        "show": False,  # owner call 2026-10-16: picker ships the top-3 only
        "coverage": "ch",
        "fallback_min_zoom": 7,
        "style": lib.swisstopo_pixelkarte_style(),
        "styl_ignored_rules": ["*"],  # external-derived: styl skips wholesale
        "anchors": None,  # raster — overlays stack on top in slot order
        "attributions": ["swisstopo"],
    },
    {
        "slug": "maptiler-hybrid",
        "role": MapLayer.Role.basemap,
        "name": "Satellit hybrid",
        "i18n": {
            "name_en": "Satellite hybrid",
            "name_fr": "Satellite hybride",
            "name_it": "Satellite ibrido",
        },
        "description": "MapTiler satellite hybrid.",
        "spec": MapLayer.Spec.high,
        "order": 4,
        "show": False,  # owner call 2026-10-16: picker ships the top-3 only
        "style_url": (
            "https://api.maptiler.com/maps/hybrid/style.json"
            "?key={{env:WODORE_MAPTILER_API_KEY}}"
        ),
        # Upstream "Satellite Hybrid": imagery, the street overlay
        # ("Tunnel" … "Country border") and the labels ("Road labels"
        # … "Continent labels") — 17 layers, snapshotted under
        # ``fixtures/style_layers/maptiler-hybrid.json``. The row's
        # former anchors put ``ways`` under the streets and ``background``
        # above them — swapped strata from a different style generation.
        "anchors": {
            "background": {"before": "Tunnel"},
            "routes": {"before": "Road labels"},
            "places": {"before": "Place labels"},
            "ways": {"before": "Place labels"},
        },
        "attributions": ["maptiler"],
    },
    {
        "slug": "openfreemap-liberty",
        "role": MapLayer.Role.basemap,
        # a proper name — identical in every language
        "name": "OpenFreeMap liberty",
        "i18n": {
            "name_en": "OpenFreeMap liberty",
            "name_fr": "OpenFreeMap liberty",
            "name_it": "OpenFreeMap liberty",
        },
        "description": "Keyless OpenFreeMap liberty style.",
        "spec": MapLayer.Spec.high,
        "order": 10,
        "show": False,  # automatic keyless fallback, not a product entry
        "style_url": "https://tiles.openfreemap.org/styles/liberty",
        # Upstream layer ids (``fixtures/style_layers/openfreemap-liberty.json``).
        # Unlike the wodore fixture of it, the upstream style keeps no
        # peak layers and lists its place labels last: areas above the
        # fills, routes above roads and bridges and under every label,
        # icons under the place labels (village first in style order).
        "anchors": {
            "background": {"before": "aeroway_runway"},
            "routes": {"before": "waterway_line_label"},
            "places": {"before": "label_village"},
            "ways": {"before": "label_village"},
        },
        "attributions": ["openfreemap"],
    },
    {
        "slug": "mapy-outdoor",
        "role": MapLayer.Role.basemap,
        "name": "Mapy.com Outdoor (Referenz)",
        "i18n": {
            "name_en": "Mapy.com outdoor (reference)",
            "name_fr": "Mapy.com Plein air (référence)",
            "name_it": "Mapy.com Outdoor (riferimento)",
        },
        "description": (
            "Seznam tourist map — keyless compare reference for the outdoor "
            "cartography; needs MAPY_COM_API_KEY (free tier: 250k tiles/month)."
        ),
        "spec": MapLayer.Spec.high,
        "order": 11,
        "show": False,  # reference/compare entry, not a product basemap
        "style": _fixture_style("mapy-outdoor"),
        "styl_ignored_rules": ["*"],  # external-derived: styl skips wholesale
        "anchors": None,  # raster — overlays stack on top in slot order
        "attributions": ["mapy"],
    },
]


#: Env-registry entries the map catalog references (``envvars.EnvVar``).
#: Seeded only when missing — re-runs never touch values an operator set
#: in the admin (get_or_create semantics).
ENV_REGISTRY_ENTRIES: list[dict[str, str]] = [
    {
        "name": "WODORE_MAPTILER_API_KEY",
        "description": (
            "MapTiler hybrid satellite basemap (maptiler-hybrid layer style URL)"
        ),
    },
    {
        "name": "MAPY_COM_API_KEY",
        "description": "Mapy.com outdoor reference basemap (mapy-outdoor layer)",
    },
    {
        "name": "TRANSITLAND_API_KEY",
        "description": (
            "Transitland v2 vector tiles API key — the transport-stops "
            "overlay's Martin passthrough upstream auth (server-side "
            "apikey header; never appears in a client-visible URL)"
        ),
    },
]


#: Style-source kinds of a seed definition and of a stored row.
_INLINE, _EXTERNAL, _BOUND = "inline", "external", "bound"

#: Ownership states of a layer row's style content towards the seed (D7).
#: The first four WRITE the seed's style content; the last two leave the
#: stored content untouched and are reported.
_CREATED = "created"
_OWNED = "owned"  # untouched since the last seed — follows the seed
_CLAIMED = "claimed"  # no digest recorded (or another stored kind: rollback)
_RECLAIMED = "reclaimed"  # --force-styles
_CUSTOMIZED = "customized"
_DETACHED = "detached"
_STYLE_WRITTEN = frozenset({_CREATED, _OWNED, _CLAIMED, _RECLAIMED})

#: Ownership states of a template row.
_TEMPLATE_UPDATED = "updated"
_TEMPLATE_UNCHANGED = "unchanged"


def _reference_fixture(slug: str, spec: str, profile: str) -> dict[str, Any] | None:
    """The committed pre-conversion document of a POI overlay row
    (``fixtures/style_parity/<slug>--<spec>--<profile>.json``), ``None``
    when the seed ships no reference for the row."""
    path = PARITY_FIXTURES / f"{slug}--{spec}--{profile}.json"
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError) as exc:
        msg = f"parity fixture {path} unreadable: {exc}"
        raise CommandError(msg) from exc


def _stored_kind(row: MapLayer) -> str:
    """The style-source kind a stored row carries."""
    if row.style_template is not None:
        return _BOUND
    if row.style_url:
        return _EXTERNAL
    return _INLINE


def _ownership_state(
    existing: MapLayer | None, source: _StyleSource, force: bool
) -> str:
    """The seed's right to overwrite a row's style content (design D7).

    * no row → ``created``;
    * the seed binds a template, the row is inline/external:
      ``--force-styles`` → ``reclaimed``; no digest recorded (a database
      from before the change) or the stored content still hashes to the
      recorded digest (seeded inline by the previous release, untouched
      — the converting run) → ``claimed``; otherwise the row was edited
      since the last seed — a detached row → ``detached``: never re-bound
      without ``--force-styles``, its style, rules version and ignore
      list stay;
    * the stored kind differs otherwise (a stored bound row with an
      inline seed definition — rollback, redeploy) or no digest is
      recorded → ``claimed``, like a first run;
    * the stored content hashes to the recorded digest → ``owned``,
      else ``customized`` (a hand edit since the last seed).

    With the template identity inside the fingerprint (review round 3,
    S4) a seed row a curator re-bound to another template arrives here
    with a digest MISMATCH — its content names the other template — and
    is ``customized`` like any edit; an untouched row whose seed
    definition moved to another template hashes to its digest, is
    ``owned`` and follows (``_plan_layer`` writes the new reference).
    """
    if existing is None:
        return _CREATED
    stored = _stored_kind(existing)
    if source.kind == _BOUND and stored != _BOUND:
        if force or _inline_row_awaiting_the_template(existing):
            return _RECLAIMED if force else _CLAIMED
        return _DETACHED
    if force:
        return _RECLAIMED
    if stored != source.kind:
        return _CLAIMED
    if not existing.seed_digest:
        return _CLAIMED
    current = binding.content_digest(binding.row_seeded_content(existing))
    return _OWNED if current == existing.seed_digest else _CUSTOMIZED


def _ignored_list(value: Any) -> list[str] | None:
    """A styl ignore list as stored (``None`` when there is none)."""
    return [str(rule) for rule in value] if isinstance(value, (list, tuple)) else None


def _inline_row_awaiting_the_template(existing: MapLayer) -> bool:
    """An inline/external row whose seed definition now binds a template
    is CLAIMED (not left detached) when nothing speaks for a hand edit
    since the last seed: no digest recorded (a database from before the
    change — claimed as every deploy does today, the run reports rows
    differing from the reference fixture) or a digest still matching the
    stored content (seeded inline by the previous release — the
    converting run). A digest MISMATCH is an edit — a curator's hand edit
    or a detached row, which the detach action leaves with the digest of
    its bound days — and is never re-bound without ``--force-styles``."""
    if not existing.seed_digest:
        return True
    return binding.content_digest(binding.row_seeded_content(existing)) == (
        existing.seed_digest
    )


def _upsert(
    manager: Manager[Any], lookup: dict[str, Any], defaults: dict[str, Any]
) -> Any:
    """``update_or_create`` for the small registries (slots, parameters,
    organizations, legend links) that saves only what differs: an
    unchanged row is not written, so its ``modified`` timestamp stays
    put. (A re-saved ``Organization`` would move the ``huts``/``geoplaces``
    tile versions — they aggregate ``Organization.modified`` — and with
    them every ``?v=`` token of a layer serving those tiles: a no-op
    deploy would rotate the CDN cache for nothing.)"""
    existing = manager.filter(**lookup).first()
    if existing is None:
        # lookup keys may ride the definition too (they never differ)
        return manager.create(**{**defaults, **lookup})
    changes = {
        name: value
        for name, value in defaults.items()
        if getattr(existing, name) != value
    }
    if changes:
        manager.filter(pk=existing.pk).update(**changes)
    return existing


#: Layer-row fields the fingerprint covers — compared in the
#: fingerprints' own number-normalized form, so "equal" here means
#: "hashes to the same digest" (review round 3, B1).
_LAYER_FINGERPRINT_FIELDS: frozenset[str] = frozenset({"style", "style_bindings"})

#: Template-row fields compared the same way.
_TEMPLATE_FINGERPRINT_FIELDS: frozenset[str] = frozenset(
    {"document", "bindings_schema"}
)


def _same_as_stored(
    name: str, stored: Any, value: Any, fingerprinted: frozenset[str]
) -> bool:
    """Whether a seed value equals the stored one.

    Fingerprinted JSON fields compare in the number-normalized canonical
    form the digest uses (``binding.normalized_json``): the admin editor
    stores ``5.0`` as ``5``, Python's ``==`` would call ``True`` and ``1``
    equal while the digest does not — comparing anything other than the
    fingerprint's own form let a row be left unwritten yet recorded as
    customized (review round 3, B1). Every other field compares plainly.
    """
    if name in fingerprinted:
        return binding.normalized_json(stored) == binding.normalized_json(value)
    if name == "i18n":
        # NULL and the empty mapping are the same "no translations": the
        # column stores NULL for ``{}`` on INSERT and ``{}`` from an
        # UPDATE — either stored form is stable
        return (stored or {}) == (value or {})
    return stored == value


def _diff(
    fields: dict[str, Any],
    existing: MapLayer | MapStyleTemplate | None,
    fingerprinted: frozenset[str] = _LAYER_FINGERPRINT_FIELDS,
) -> dict[str, Any]:
    """The fields whose seed value differs from the stored row (all of
    them on a new row) — exactly what is written."""
    if existing is None:
        return dict(fields)
    return {
        name: value
        for name, value in fields.items()
        if not _same_as_stored(name, getattr(existing, name), value, fingerprinted)
    }


#: Every slot a basemap's ``anchors`` must name. A partial set is how the
#: stacking broke: only ``routes`` and ``places`` were anchored, so lines
#: and icons shared the client's fallback insertion point.
SLOT_SLUGS: tuple[str, ...] = tuple(slot["slug"] for slot in SLOTS)


def _layer_ids(document: dict[str, Any] | None) -> list[str]:
    """The layer ids of a style document in style order (render order —
    the first is drawn first); empty without a document."""
    if not isinstance(document, dict):
        return []
    return [
        str(layer.get("id", ""))
        for layer in document.get("layers", [])
        if isinstance(layer, dict)
    ]


def anchor_shape_problems(anchors: Any) -> list[str]:
    """Shape of a basemap's slot ``anchors``: a key for EVERY slot of the
    registry (``None`` — a raster basemap — is fine) and nothing else,
    each ``{{"before": "<layer id>"}}``."""
    if anchors is None:
        return []
    if not isinstance(anchors, dict):
        return ["anchors must be an object keyed by slot, or null"]
    problems: list[str] = []
    missing = [slug for slug in SLOT_SLUGS if slug not in anchors]
    if missing:
        problems.append("no anchor for slot(s) " + ", ".join(missing))
    unknown = sorted(str(key) for key in anchors if key not in SLOT_SLUGS)
    if unknown:
        problems.append(
            "anchor key(s) outside the slot registry: " + ", ".join(unknown)
        )
    for slug in SLOT_SLUGS:
        before = anchors.get(slug)
        before = before.get("before") if isinstance(before, dict) else None
        if not isinstance(before, str) or not before:
            problems.append(
                f"{slug}: the anchor must be {{'before': '<layer id>'}}, "
                f"got {anchors.get(slug)!r}"
            )
    return problems


def anchor_target_problems(anchors: Any, layer_ids: list[str]) -> list[str]:
    """Which slot anchors of a basemap name a layer its style lacks —
    the client drops an anchor it cannot resolve, so that slot lands on
    top of the map whatever the other anchors say."""
    if not isinstance(anchors, dict):
        return []
    return [
        f"{slug}: anchor layer {anchors[slug]['before']!r} is not a layer of "
        "this basemap's style"
        for slug in SLOT_SLUGS
        if isinstance(anchors.get(slug), dict)
        and isinstance(anchors[slug].get("before"), str)
        and anchors[slug]["before"] not in layer_ids
    ]


def _anchor_check(
    label: str,
    role: str,
    anchors: Any,
    source: _StyleSource,
    style_written: bool,
    existing: MapLayer | None,
) -> tuple[list[str], list[str]]:
    """Slot ``anchors`` of a row as ``(problems, notes)`` — the problems
    fail the gate (a bad seed definition), the notes are only reported.

    Only basemap rows carry anchors. The shape is checked always; the
    anchor LAYERS against the document the row serves AFTER the run when
    that document is ours: the seed's when the style is written (a
    problem fails the gate), the stored one of a row whose style the seed
    leaves alone — a hand-edited basemap (the seed writes its anchors
    there like any other non-style field; anchors the stored style lacks
    are reported, the row is never refused on them). An external
    ``style_url`` is not our document: the shape is all the seed checks
    — the test suite verifies the ids against the committed layer
    snapshot (``fixtures/style_layers/``)."""
    if role != MapLayer.Role.basemap:
        if anchors is not None:
            return [f"{label}: only basemap rows carry slot anchors"], []
        return [], []
    shape = anchor_shape_problems(anchors)
    if anchors is None:
        return shape, []
    if source.kind != _INLINE:
        return shape, []
    document: dict[str, Any] | None
    if style_written:
        document = source.style
    elif existing is not None:
        document = _stored_document(existing)
    else:
        document = None
    if document is None:
        return shape, []
    targets = anchor_target_problems(anchors, _layer_ids(document))
    if style_written:
        return [f"{label}: {problem}" for problem in (*shape, *targets)], []
    return shape, [
        f"{label}: anchor(s) name layers the stored (hand-edited) style lacks — "
        + "; ".join(targets)
        + " — the row keeps its style; map_seed --force-styles reclaims it"
    ]


#: Name prefix of the ``modified``-stamping trigger every TimeStamped model
#: gets (``server.core.apps`` registers ``upd_mod_<md5(table)[:8]>``).
_MODIFIED_TRIGGER_PREFIX = "upd_mod_"


def _modified_trigger_uris(model: type[Model]) -> list[str]:
    """pgtrigger URIs of a model's ``upd_mod`` BEFORE UPDATE trigger, which
    sets ``modified = NOW()`` on every UPDATE (basemaps migrations 0001 /
    0019) — in the form ``pgtrigger.ignore`` takes:
    ``app_label.Model:trigger_name``. Only that trigger: any other trigger
    registered on the model later keeps firing on a digest-only write."""
    return [
        f"{model._meta.label}:{trigger.name}"
        for trigger in getattr(model._meta, "triggers", ())
        if trigger.name.startswith(_MODIFIED_TRIGGER_PREFIX)
    ]


def _write_row(existing: MapLayer | MapStyleTemplate, writes: dict[str, Any]) -> None:
    """One UPDATE on a stored style-owning row (``writes`` is non-empty).

    A DIGEST-ONLY write — nothing but ``seed_digest`` differs: a
    fingerprint first recorded on an otherwise unchanged row (a database
    from before the change, a digest-less template) — must not move
    ``modified`` (the spec: "recording a digest on an otherwise unchanged
    row SHALL NOT move its ``modified`` timestamp", so no ``?v=`` token
    rotates on the first run after the deploy). The trigger is
    pgtrigger-managed and honors ``pgtrigger.ignore`` for exactly that
    statement (precedent: the external_links migration 0011 backfill). Any
    other write changed content the tokens version — there the trigger
    fires as usual.
    """
    model = type(existing)
    if set(writes) == {"seed_digest"}:
        uris = _modified_trigger_uris(model)
        # no URI -> nothing to ignore (a bare ``pgtrigger.ignore()`` would
        # ignore EVERY trigger)
        ignored = pgtrigger.ignore(*uris) if uris else contextlib.nullcontext()
        with ignored:
            model.objects.filter(pk=existing.pk).update(**writes)
        return
    model.objects.filter(pk=existing.pk).update(**writes)


def _layer_i18n(parent: dict[str, Any]) -> dict[str, str] | None:
    """A layer entry's translations for the row's ``i18n`` column.

    ``None`` — the column's own "no translations", what an INSERT stores
    for an empty mapping — for an entry without any (the presence rows
    and templates are admin-facing internals and stay untranslated).
    """
    translations = parent.get("i18n")
    return dict(translations) if translations else None


def _linked_parameter_slugs(existing: MapLayer | None) -> set[str]:
    """Slugs of the parameters linked to a stored row."""
    if existing is None:
        return set()
    return set(
        MapLayerParameter.objects.filter(layer=existing).values_list(
            "parameter__slug", flat=True
        )
    )


def _stored_document(row: MapLayer) -> dict[str, Any] | None:
    """The document a stored row serves today (``None`` when it has none
    or a bound document cannot be produced)."""
    try:
        document = row.effective_style()
    except binding.BindingError:
        return None
    return document if isinstance(document, dict) else None


#: What an unknown parameter token on a curator row (a bound row the seed
#: does not define) asks of the operator — the seed never edits its links.
_CURATOR_PARAMETER_REMEDY = (
    " — the seed does not manage this row's parameter links: link the "
    "parameter on the row (admin) or detach the row from the template, "
    "then re-run"
)


def _with_curator_remedy(message: str) -> str:
    """A gate message about a curator row, with the remedy appended when
    the problem is a parameter token the row does not link."""
    if "Unknown parameter token(s)" in message:
        return message + _CURATOR_PARAMETER_REMEDY
    return message


def _bound_for_tokens(
    template: _TemplatePlan,
    bindings: Any,
    slug: str,
    min_zoom: float | None,
    max_zoom: float | None,
) -> Any:
    """The document a row bound to ``template`` serves AFTER the run — the
    template's post-run document bound with ``bindings`` and the row's
    built-ins — for the parameter-token rule (a ``json`` binding may carry
    a parameter token, a ``null`` one may remove a node that did). A
    document that cannot be bound is scanned unbound: its parameter tokens
    are the template's own, and the gate names the binder error."""
    values = binding.effective_values(
        template.schema,
        bindings if isinstance(bindings, dict) else None,
        binding.builtin_binding_values(slug, min_zoom, max_zoom),
    )
    try:
        return binding.bind_style(template.document, values)
    except binding.BindingError:
        return template.document


def _referenced_parameters(document: Any) -> set[str]:
    """Parameter slugs a document references — whole-node tokens AND
    inline occurrences inside longer strings (``…?date={{date}}&days=4``
    in a tile URL), comments stripped; binding (``layer.``) tokens are
    not parameters. The token rule of the parameter links reads this:
    a link exists only for a token the row's document references."""
    slugs: set[str] = set()
    for node in walk_tokens(strip_style_comments(document)):
        for slug in TOKEN_RE_INLINE.findall(node):
            if not slug.startswith(binding.LAYER_BINDING_PREFIX):
                slugs.add(slug)
    return slugs


def _document_problems(
    document: dict[str, Any],
    *,
    profile: str,
    styl_ignored: list[str] | None,
    parameter_slugs: set[str] | None,
) -> list[str]:
    """The per-profile stack on one document — the same stages, in the
    same order, as ``MapLayer.clean()``
    (:func:`server.apps.basemaps.models._validate_style_document`):
    structure → leftover binding tokens → parameter tokens vs. the row's
    links (``None`` skips) → the subset walker → styl (an absent binary
    skips; E-codes minus the ignore list block)."""
    return _validate_style_document(
        document,
        profile=profile,
        parameter_slugs=parameter_slugs,
        styl_ignored=styl_ignored,
    )


def _template_key_gaps(
    label: str, template: _TemplatePlan, seed_keys: set[str]
) -> list[str]:
    """Required keys a CUSTOMIZED template's document needs that the seed
    no longer provides (design D7) — one report line each. A key the
    stored row does not carry either fails the gate separately (the
    schema check in ``Command._bound_problems`` names it)."""
    if not isinstance(template.schema, dict):
        return []
    needed: set[str] = set()
    for key in binding.binding_tokens(template.document):
        entry = template.schema.get(key)
        if (
            key not in binding.BUILTIN_BINDING_KEYS
            and isinstance(entry, dict)
            and "default" not in entry
        ):
            needed.add(key)
    return [
        f"{label}: template {template.label} is customized and needs the binding "
        f"{key!r}, which the seed no longer provides — the row keeps its "
        "stored value when it has one"
        for key in sorted(needed - seed_keys)
    ]


@dataclass(frozen=True)
class _StyleSource:
    """A seed definition's style source — exactly one of inline ``style``,
    external ``style_url`` or a bound template (``template`` plan +
    ``style_bindings``)."""

    kind: str
    style: dict[str, Any] | None = None
    style_url: str | None = None
    template: _TemplatePlan | None = None
    bindings: dict[str, Any] | None = None


@dataclass
class _TemplatePlan:
    """Ownership plan of one template row (``Command._plan_templates``)."""

    key: tuple[str, str]
    #: the seed's values (name, description, document, bindings_schema,
    #: version, styl_ignored_rules)
    fields: dict[str, Any]
    existing: MapStyleTemplate | None
    state: str
    #: what differs from the stored row (everything on a new row)
    writes: dict[str, Any]
    #: the document and schema the bound rows see AFTER this run — the
    #: seed's, or the stored ones of a customized template
    document: dict[str, Any]
    schema: dict[str, dict[str, Any]] | None
    #: the stored row (``None`` until ``_apply_template`` creates it)
    row: MapStyleTemplate | None = None

    @property
    def label(self) -> str:
        return f"{self.key[0]} [{self.key[1]}]"

    @property
    def profile(self) -> str:
        return self.key[1]

    @property
    def existing_id(self) -> int | None:
        return self.existing.pk if self.existing is not None else None

    @property
    def document_written(self) -> bool:
        """True when the template's document or schema changes in this
        run (a new row, or either field in the write set) — every row
        bound to it then serves a new document and is gated."""
        return self.existing is None or bool(
            {"document", "bindings_schema"} & set(self.writes)
        )

    @property
    def styl_ignored(self) -> list[str] | None:
        """The styl ignore list of the documents bound AFTER this run."""
        existing = self.existing
        if self.state == _CUSTOMIZED and existing is not None:
            return _ignored_list(existing.styl_ignored_rules)
        return _ignored_list(self.fields["styl_ignored_rules"])


@dataclass
class _LayerPlan:
    """Plan of one layer row: the seed's values, the ownership decision
    and the write set (``Command._plan_layer``)."""

    variant: dict[str, Any]
    parent: dict[str, Any]
    slug: str
    spec: str
    profile: str
    existing: MapLayer | None
    source: _StyleSource
    #: non-style fields (always seed-owned)
    fields: dict[str, Any]
    #: style-source fields (style, style_url, style_bindings, version,
    #: styl_ignored_rules) — written only with the style content
    style_fields: dict[str, Any]
    state: str
    writes: dict[str, Any]
    style_written: bool
    #: the template plan a bound row binds (``None`` for inline/external)
    template: _TemplatePlan | None
    #: the bindings the row carries after the run (written or stored)
    bindings: dict[str, Any] | None
    #: what the row was before the run (owned/claimed/customized/
    #: detached/created) — decides what is reported when ``state`` is
    #: ``reclaimed`` under ``--force-styles``
    reported_state: str
    #: problems found while planning (profile mismatch) — the gate turns
    #: them into a ``CommandError``
    schema_problems: list[str]
    #: slot-anchor problems of a basemap definition (``_anchor_check``) —
    #: the gate turns them into a ``CommandError`` too
    anchor_problems: list[str]
    #: non-failing notes (a customized template's key gaps) — reported
    reports: list[str]
    template_fk_changes: bool
    wanted_parameters: dict[str, Any]
    #: the parameter links the row carries after the run (token rule)
    parameter_slugs: set[str]

    @property
    def label(self) -> str:
        return f"{self.slug} [{self.spec}/{self.profile}]"

    @property
    def style_content_written(self) -> bool:
        """True when this run writes the row's style CONTENT — a new row,
        or a changed document, bindings, URL or template (a recorded
        digest alone is not content)."""
        if self.existing is None:
            return True
        return (
            bool({"style", "style_url", "style_bindings"} & set(self.writes))
            or self.template_fk_changes
        )


class _SeedReport:
    """What the run did to style content — the operator-facing half of
    the ownership rule (D7): every row left untouched is named."""

    def __init__(self) -> None:
        self.created = 0
        self.updated = 0
        self.templates_created = 0
        self.templates_updated = 0
        self.templates_unchanged = 0
        self.templates_customized: list[str] = []
        self.templates_reclaimed: list[str] = []
        self.bound_rows = 0
        self.style_writes = 0
        self.claimed = 0
        self.customized: list[str] = []
        self.detached: list[str] = []
        self.reclaimed: list[str] = []
        self.reference_checked = 0
        self.reference_differences: list[str] = []
        self.key_gaps: list[str] = []
        #: anchors of a basemap whose STORED (hand-edited) style lacks the
        #: anchor layers — reported, never refused (``_anchor_check``)
        self.anchor_warnings: list[str] = []

    def note_layer(self, plan: _LayerPlan) -> None:
        """Record one row's ownership outcome — and, for a digest-less POI
        row about to be claimed, whether its stored document equals the
        committed reference fixture (reported, never refused: design D7)."""
        state = plan.reported_state
        if state == _RECLAIMED or (
            plan.state == _RECLAIMED and state in (_CUSTOMIZED, _DETACHED)
        ):
            self.reclaimed.append(plan.label)
        elif state == _CUSTOMIZED:
            self.customized.append(plan.label)
        elif state == _DETACHED:
            self.detached.append(plan.label)
        elif state == _CLAIMED:
            self.claimed += 1
        if plan.template is not None and state != _DETACHED:
            self.bound_rows += 1
        self.key_gaps.extend(plan.reports)
        existing = plan.existing
        if state != _CLAIMED or existing is None or existing.seed_digest:
            return
        reference = _reference_fixture(plan.slug, plan.spec, plan.profile)
        if reference is None:
            return
        self.reference_checked += 1
        stored = _stored_document(existing)
        # compared in the fingerprints' number-normalized form: an editor
        # re-save (``5.0`` → ``5``) is not a difference to report
        if stored is not None and binding.normalized_json(
            strip_style_comments(stored)
        ) != binding.normalized_json(reference):
            self.reference_differences.append(plan.label)

    def finish(self, stdout: Any, style: Any) -> None:
        """Print the ownership outcome after the seed summary."""
        for label in self.templates_customized:
            stdout.write(
                style.WARNING(
                    f"  ⚠ style template customized — left untouched: {label} "
                    "(map_seed --force-styles reclaims)"
                )
            )
        for label in self.customized:
            stdout.write(
                style.WARNING(
                    f"  ⚠ customized — left untouched: {label} (style content "
                    "edited since the last seed; map_seed --force-styles reclaims)"
                )
            )
        for label in self.detached:
            stdout.write(
                style.WARNING(
                    f"  ⚠ detached — left untouched: {label} (an inline row whose "
                    "seed definition binds a template; map_seed --force-styles "
                    "re-attaches)"
                )
            )
        for label in self.templates_reclaimed:
            stdout.write(
                style.WARNING(f"  ↺ style template reclaimed (--force-styles): {label}")
            )
        for label in self.reclaimed:
            stdout.write(style.WARNING(f"  ↺ reclaimed (--force-styles): {label}"))
        for note in self.anchor_warnings:
            stdout.write(style.WARNING(f"  ⚠ {note}"))
        for note in self.key_gaps:
            stdout.write(f"  ℹ {note}")
        for label in self.reference_differences:
            stdout.write(
                style.WARNING(
                    f"  ⚠ differs from the reference fixture: {label} — hand edit, "
                    "or seeded by an older release? (claimed, as every deploy does "
                    "today)"
                )
            )
        templates_total = (
            self.templates_created
            + self.templates_updated
            + self.templates_unchanged
            + len(self.templates_customized)
            + len(self.templates_reclaimed)
        )
        summary = (
            f"Style templates: {templates_total} defined — "
            f"{self.templates_created} created, {self.templates_updated} updated, "
            f"{self.templates_unchanged} unchanged"
        )
        if self.templates_customized:
            summary += f", {len(self.templates_customized)} customized"
        if self.templates_reclaimed:
            summary += f", {len(self.templates_reclaimed)} reclaimed"
        stdout.write(summary + ".")
        stdout.write(
            f"Style ownership: {self.bound_rows} template-bound row(s), "
            f"{self.style_writes} row(s) with style content written, "
            f"{self.claimed} claimed (no digest recorded), "
            f"{len(self.customized)} customized, {len(self.detached)} detached, "
            f"{len(self.reclaimed)} reclaimed."
        )
        if self.reference_checked:
            stdout.write(
                f"POI reference check: {len(self.reference_differences)} of "
                f"{self.reference_checked} digest-less row(s) differ from the "
                "reference fixture."
            )


class Command(BaseCommand):
    """Provision the map layer catalog (idempotent; style content by fingerprint)."""

    help = (
        "Seed map slots, parameters, style templates, layers and links "
        "(frontend parity). Style content is owned by content fingerprint: "
        "customized templates, inline styles and bindings are left untouched "
        "and reported unless --force-styles reclaims them."
    )

    @override
    def add_arguments(self, parser: Any) -> None:
        parser.add_argument(
            "--force-styles",
            action="store_true",
            help=(
                "Reclaim style content the seed no longer owns: overwrite "
                "customized templates, inline styles and bindings with the seed "
                "definitions, re-attach detached rows (inline rows whose seed "
                "definition binds a template) and record the new digests."
            ),
        )

    @override
    def handle(self, *args: Any, **options: Any) -> None:
        force = bool(options["force_styles"])
        report = _SeedReport()

        slots = self._seed_slots()
        self._gate_parameters()
        params = self._seed_parameters()
        orgs = self._seed_orgs()
        coverage = self._seed_coverage()
        self._seed_env_registry()

        self._retire_merged_layers()

        # transport-stops paint follows the live `transport` category
        # tree (the legend/filter resolve from the same rows) — rebuild
        # the two style documents with the DB colors before seeding.
        self._apply_transport_palette()

        # TWO-PHASE (map-style-templates D7/D9): plan every template and
        # layer row, gate every style document about to be written, and
        # only then write — templates first (a row cannot bind a template
        # that does not exist yet), layers second. A failing gate aborts
        # with nothing style-related written.
        template_plans = self._plan_templates(force)
        templates = {plan.key: plan for plan in template_plans}
        layer_plans = [
            self._plan_layer(
                variant, definition, slots, params, coverage, templates, force, report
            )
            for definition in LAYERS
            for variant in (definition, *definition.get("variants", []))
        ]
        self._gate(template_plans, layer_plans)
        # ONE transaction for the whole write phase (review round 3, S6):
        # a failure between the templates and the rows rolls the templates
        # back too — never a rewritten template left behind with bound rows
        # that were not validated against it (the serve-time guard would
        # keep those layers out until the next run). The digest-only
        # writes' ``pgtrigger.ignore`` is transaction-safe: on psycopg 3
        # it prepends a transaction-local ``set_config('pgtrigger.ignore',
        # …, true)`` to each statement of its context and flushes the
        # setting when the context exits inside an atomic block.
        with transaction.atomic():
            for plan in template_plans:
                self._apply_template(plan, report)
            for plan in layer_plans:
                created, updated = self._apply_layer(plan, params, orgs)
                report.created += created
                report.updated += updated

        self.stdout.write(
            self.style.SUCCESS(
                f"Seed complete: {report.created} created, {report.updated} "
                f"updated, {MapLayer.objects.count()} layer rows total."
            )
        )
        report.finish(self.stdout, self.style)

    # ── Steps ──────────────────────────────────────────────────────────

    def _seed_env_registry(self) -> None:
        """Ensure the env-registry rows the catalog references exist.

        ``get_or_create`` only — an operator's value / is_active /
        env_fallback settings are never overwritten on re-runs.
        """
        from server.apps.envvars.models import EnvVar

        for entry in ENV_REGISTRY_ENTRIES:
            _, was_created = EnvVar.objects.get_or_create(
                name=entry["name"],
                defaults={
                    "value": "",
                    "env_fallback": True,
                    "is_active": True,
                    "description": entry["description"],
                },
            )
            if was_created:
                self.stdout.write(f"Env registry entry created: {entry['name']}")

    def _retire_merged_layers(self) -> None:
        """Drop layers merged into another seed definition.

        ``huts-availability`` was folded into ``huts`` (one overlay, both
        sources). Seed rows for retired slugs are deleted explicitly —
        the seed never deletes *curator-added* rows, only its own former
        identities. The slug-level legend goes with the layer (kept only
        when another layer still references it).

        Not retired: ``transport-stops [medium/full]``. #453 dropped it
        here when the overlay became a single subset row; the owner
        decision of 2026-11-15 gave the overlay its full parent back, and
        the leftover deletion recreated the row — new pk, new ``modified``
        — on every run (a token rotation per deploy for nothing).
        """
        retired = ("huts-availability",)
        layers = MapLayer.objects.filter(slug__in=retired)
        legend_ids = set(
            layers.exclude(legend=None).values_list("legend_id", flat=True)
        )
        deleted, _ = layers.delete()
        if deleted:
            self.stdout.write(
                f"  Removed merged layer rows: {deleted} ({', '.join(retired)})"
            )
            # Legends orphaned by the merge (no layer references them anymore)
            MapLegend.objects.filter(pk__in=legend_ids, layers__isnull=True).delete()

    def _seed_slots(self) -> dict[str, MapSlot]:
        """Upsert the slot registry (``SLOTS``) — written only where a row
        differs, so the run that adds ``routes`` and ``places`` and
        re-sorts ``ways`` writes exactly those and a no-op run nothing."""
        slots: dict[str, MapSlot] = {}
        for data in SLOTS:
            slot = _upsert(MapSlot.objects, {"slug": data["slug"]}, dict(data))
            slots[slot.slug] = slot
        return slots

    def _gate_parameters(self) -> None:
        """Reserved-prefix gate on the seed's parameter definitions — the
        upsert below bypasses ``MapParameter.clean()``, and the ``layer.``
        prefix belongs to style-template binding tokens (D10)."""
        reserved = [
            data["slug"] for data in PARAMETERS if data["slug"].startswith("layer.")
        ]
        if reserved:
            msg = "parameter slug(s) use the reserved 'layer.' prefix: " + ", ".join(
                reserved
            )
            raise CommandError(msg)

    def _seed_parameters(self) -> dict[str, MapParameter]:
        params: dict[str, MapParameter] = {}
        for data in PARAMETERS:
            param = _upsert(
                MapParameter.objects,
                {"slug": data["slug"]},
                {
                    "kind": data["kind"],
                    "label": data["label"],
                    "description": data["description"],
                    "default": data["default"],
                    "constraints": data["constraints"],
                },
            )
            params[param.slug] = param
        return params

    def _seed_orgs(self) -> dict[str, Organization]:
        orgs: dict[str, Organization] = {}
        for data in ORGS:
            org = _upsert(
                Organization.objects,
                {"slug": data["slug"]},
                {
                    "name": data["name"],
                    "attribution": data["attribution"],
                    "url": data["url"],
                },
            )
            orgs[org.slug] = org
        return orgs

    def _seed_coverage(self) -> MapCoverage:
        west, south, east, north = CH_BBOX
        geometry = MultiPolygon(
            Polygon(
                (
                    (west, south),
                    (east, south),
                    (east, north),
                    (west, north),
                    (west, south),
                )
            )
        )
        existing = MapCoverage.objects.filter(slug="ch").first()
        if existing is None:
            return MapCoverage.objects.create(
                slug="ch",
                name="Switzerland + border strips",
                provenance="Frontend ch-swisstopo-full bbox parity",
                geometry=geometry,
            )
        changes: dict[str, Any] = {}
        if existing.name != "Switzerland + border strips":
            changes["name"] = "Switzerland + border strips"
        if existing.provenance != "Frontend ch-swisstopo-full bbox parity":
            changes["provenance"] = "Frontend ch-swisstopo-full bbox parity"
        if existing.geometry is None or not existing.geometry.equals_exact(geometry, 0):
            changes["geometry"] = geometry
        if changes:
            MapCoverage.objects.filter(pk=existing.pk).update(**changes)
        return existing

    def _apply_transport_palette(self) -> None:
        """Rebuild the transport-stops styles from the live category rows.

        The legend is category-driven and reads ``transport`` children
        colors at serve time — baking the same colors into the paint at
        seed time keeps map and legend from drifting apart. Missing
        rows (or the model-default green) keep the seed_lib fallback
        palette.
        """
        from server.apps.categories.models import Category

        colors: dict[str, str] = {}
        for slug, _basic in lib.TRANSPORT_MODES:
            category = Category.objects.filter(
                slug=slug, parent__slug="transport", is_active=True
            ).first()
            if category and category.color != "#4B8E43":
                colors[slug] = category.color
        for definition in LAYERS:
            if definition.get("slug") == "transport-stops":
                definition["style"] = lib.transport_style(colors)
                # the subset twin must ride the same live colors or the
                # Leaflet fallback drifts from the legend on the first
                # admin color change
                for variant in definition.get("variants", []):
                    if variant.get("profile") == MapLayer.Profile.subset:
                        variant["style"] = lib.transport_style_subset(colors)

    # ── Style templates (seeded before the rows that bind them) ───────

    def _plan_templates(self, force: bool) -> list[_TemplatePlan]:
        """Ownership plan of every template the seed defines (D7).

        A template is fingerprinted over its ``document`` AND
        ``bindings_schema`` — a schema-only admin edit is an edit. A row
        whose stored content no longer hashes to the recorded digest was
        edited in the admin — it is left untouched AS A WHOLE (document,
        schema, rules version, ignore list, labels) and reported, unless
        ``--force-styles`` reclaims it. Otherwise only the fields that
        differ are written — ``document`` and ``bindings_schema`` compared
        in the fingerprint's number-normalized form, so a template the
        editor re-saved in that form is unchanged, not customized (review
        round 3, B1); a row that differs in nothing is not written
        (no ``modified`` bump, no ``?v=`` rotation). ``document`` and
        ``schema`` are what the bound rows validate against after the
        run — the seed's, or the stored ones of a customized template.
        """
        plans: list[_TemplatePlan] = []
        for definition in STYLE_TEMPLATES:
            key = (definition["slug"], definition["profile"])
            document = definition["document"]
            fields = {
                "name": definition["name"],
                "description": definition["description"],
                "document": document,
                "bindings_schema": definition["bindings_schema"],
                "version": definition["version"],
                "styl_ignored_rules": definition.get("styl_ignored_rules"),
            }
            digest = binding.content_digest(
                binding.template_seeded_content(document, fields["bindings_schema"])
            )
            existing = MapStyleTemplate.objects.filter(
                slug=key[0], profile=key[1]
            ).first()
            writes: dict[str, Any] = {}
            if existing is None:
                state = _CREATED
                # slug/profile are the lookup key — equal by construction on
                # an existing row, part of the insert on a new one
                writes = {
                    **fields,
                    "slug": key[0],
                    "profile": key[1],
                    "seed_digest": digest,
                }
            else:
                customized = existing.seed_state() == "customized"
                if customized and not force:
                    state = _CUSTOMIZED
                else:
                    writes = _diff(fields, existing, _TEMPLATE_FINGERPRINT_FIELDS)
                    if (
                        customized
                        or {"document", "bindings_schema"} & set(writes)
                        or not existing.seed_digest
                    ):
                        # the digest follows the content it describes (a
                        # schema edit re-records it like a document edit);
                        # on a digest-less (or reclaimed) row it is
                        # recorded once
                        writes["seed_digest"] = digest
                    state = (
                        _RECLAIMED
                        if writes and customized
                        else _TEMPLATE_UPDATED
                        if writes
                        else _TEMPLATE_UNCHANGED
                    )
            # what the bound rows see after the run: the stored template of
            # a customized row, the seed's otherwise
            effective_document, effective_schema = document, fields["bindings_schema"]
            if state == _CUSTOMIZED and existing is not None:
                effective_document = existing.document
                effective_schema = existing.bindings_schema
            plans.append(
                _TemplatePlan(
                    key=key,
                    fields=fields,
                    existing=existing,
                    state=state,
                    writes=writes,
                    document=effective_document,
                    schema=effective_schema,
                    row=existing,
                )
            )
        return plans

    def _apply_template(self, plan: _TemplatePlan, report: _SeedReport) -> None:
        """Write one template plan (templates go first — see ``handle``)."""
        if plan.existing is None:
            plan.row = MapStyleTemplate.objects.create(**plan.writes)
            report.templates_created += 1
            self.stdout.write(f"Style template created: {plan.label}")
            return
        plan.row = plan.existing
        if plan.state == _CUSTOMIZED:
            report.templates_customized.append(plan.label)
        elif plan.writes:
            _write_row(plan.existing, plan.writes)
            if plan.state == _RECLAIMED:
                report.templates_reclaimed.append(plan.label)
            else:
                report.templates_updated += 1
            self.stdout.write(f"Style template updated: {plan.label}")
        else:
            report.templates_unchanged += 1

    # ── Layer rows ─────────────────────────────────────────────────────

    def _style_source(
        self,
        variant: dict[str, Any],
        parent: dict[str, Any],
        label: str,
        templates: dict[tuple[str, str], _TemplatePlan],
    ) -> _StyleSource:
        """The seed definition's style source — exactly one of inline
        ``style``, external ``style_url`` or a bound template
        (``style_template`` slug + ``style_bindings``). Explicit variants
        own their style source outright (a low-spec raster variant must
        not inherit the parent's style_url — the style-source constraint
        would fire)."""
        own = any(key in variant for key in ("style", "style_url", "style_template"))
        owner = variant if own else parent
        profile = variant.get("profile", parent.get("profile", MapLayer.Profile.full))
        if "style_template" in owner:
            key = (str(owner["style_template"]), str(profile))
            plan = templates.get(key)
            if plan is None:
                msg = (
                    f"{label}: binds style template {key[0]!r} [{profile}], which "
                    "the seed does not define (map_seed.STYLE_TEMPLATES)"
                )
                raise CommandError(msg)
            bindings = owner.get("style_bindings")
            if not isinstance(bindings, dict):
                msg = f"{label}: a template-bound entry needs its style_bindings"
                raise CommandError(msg)
            return _StyleSource(_BOUND, template=plan, bindings=dict(bindings))
        if "style_url" in owner:
            return _StyleSource(_EXTERNAL, style_url=owner.get("style_url"))
        style = owner.get("style")
        if not isinstance(style, dict):
            msg = f"{label}: no style source (style, style_url or style_template)"
            raise CommandError(msg)
        return _StyleSource(_INLINE, style=style)

    def _plan_layer(
        self,
        variant: dict[str, Any],
        parent: dict[str, Any],
        slots: dict[str, MapSlot],
        params: dict[str, MapParameter],
        coverage: MapCoverage,
        templates: dict[tuple[str, str], _TemplatePlan],
        force: bool,
        report: _SeedReport,
    ) -> _LayerPlan:
        """Plan one layer row (any variant): the seed's values for every
        field, the ownership decision on its style content, the write set
        (nothing when nothing differs) and the parameter links the row
        will carry (token rule, D7). Reads only — writes happen in
        ``_apply_layer`` after the gate."""
        slug = parent["slug"]
        spec = str(variant.get("spec", MapLayer.Spec.medium))
        profile = str(
            variant.get("profile", parent.get("profile", MapLayer.Profile.full))
        )
        label = f"{slug} [{spec}/{profile}]"
        source = self._style_source(variant, parent, label, templates)
        # Rules version default: explicit per-entry overrides win; inline
        # rows record the styl-validated style-spec release, external
        # style_url rows stay empty (not our document), bound rows stay
        # empty by constraint — the bound document's version is the
        # template's.
        if source.kind == _BOUND:
            version = ""
        elif "version" in variant or "version" in parent:
            version = str(variant.get("version", parent.get("version", "")))
        elif source.kind == _EXTERNAL:
            version = ""
        else:
            version = STYLE_SPEC_VERSION
        styl_ignored = (
            None
            if source.kind == _BOUND
            else variant.get("styl_ignored_rules", parent.get("styl_ignored_rules"))
        )

        existing = (
            MapLayer.objects.filter(slug=slug, spec=spec, profile=profile)
            .select_related("style_template", "slot", "coverage")
            .first()
        )
        # with --force-styles a customized or detached row is written like
        # any other; what it WAS decides what is reported
        state = _ownership_state(existing, source, force)
        reported_state = _ownership_state(existing, source, False)
        stored_template = existing.style_template if existing is not None else None
        # (A curator re-binding a seed row to another template needs no
        # special case here — review round 3, S4: the fingerprint names
        # the template, so the row arrives as ``customized`` and is left
        # alone, while an untouched row whose seed definition moved to
        # another template is ``owned`` and follows it below.)
        style_written = state in _STYLE_WRITTEN

        fields: dict[str, Any] = {
            "role": parent["role"],
            "name": parent["name"],
            "description": parent.get("description", ""),
            # the ``name``'s translations (see ``AMENITY_NAMES``) — seed-
            # owned as a whole: an entry without any owns an untranslated
            # name (``None``: the column's own "no translations")
            "i18n": _layer_i18n(parent),
            "icon_badge": variant.get("icon_badge", parent.get("icon_badge", "")),
            "slot": slots.get(parent["slot"]) if parent.get("slot") else None,
            "order": parent.get("order", 0),
            "show": variant.get("show", parent.get("show", True)),
            "is_default": variant.get("is_default", parent.get("is_default", False)),
            "min_zoom": variant.get("min_zoom", parent.get("min_zoom")),
            "max_zoom": variant.get("max_zoom", parent.get("max_zoom")),
            "profile": profile,
            "config": parent.get("config"),
            "interaction": parent.get("interaction"),
            "coverage": coverage if parent.get("coverage") == "ch" else None,
            "fallback_min_zoom": parent.get("fallback_min_zoom"),
            "anchors": variant.get("anchors", parent.get("anchors")),
        }
        style_fields: dict[str, Any] = {
            "style": source.style if source.kind == _INLINE else None,
            "style_url": source.style_url if source.kind == _EXTERNAL else None,
            "style_bindings": None,
            "version": version,
            "styl_ignored_rules": styl_ignored,
        }

        template = source.template if source.kind == _BOUND else None
        bindings: dict[str, Any] | None = None
        schema_problems: list[str] = []
        reports: list[str] = []
        anchor_problems, anchor_notes = _anchor_check(
            label,
            str(parent["role"]),
            fields["anchors"],
            source,
            style_written,
            existing,
        )
        report.anchor_warnings.extend(anchor_notes)
        if template is not None:
            if profile != template.profile:
                schema_problems.append(
                    f"{label}: profile mismatch — the row is {profile!r} but binds "
                    f"template {template.label}"
                )
            stored_bindings = (
                existing.style_bindings
                if existing is not None
                and existing.style_template_id == template.existing_id
                and isinstance(existing.style_bindings, dict)
                else None
            )
            if not style_written:
                # customized bindings, or a stored bound row the seed
                # leaves alone: the stored values stay
                bindings = stored_bindings
            elif template.state == _CUSTOMIZED:
                # The stored template is the admin's: write only the keys
                # its schema declares, keep declared keys the stored row
                # carries and the seed no longer provides; the gate fails
                # on a key the stored template needs and nobody provides.
                declared = binding.declared_binding_keys(template.schema)
                bindings = {
                    key: value
                    for key, value in (source.bindings or {}).items()
                    if key in declared
                }
                bindings.update(
                    {
                        key: value
                        for key, value in (stored_bindings or {}).items()
                        if key in declared and key not in bindings
                    }
                )
            else:
                bindings = dict(source.bindings or {})
            style_fields["style_bindings"] = bindings or None
            if state != _DETACHED and template.state == _CUSTOMIZED:
                # every row that stays bound to a customized template is
                # told the keys the stored template needs and the seed
                # no longer provides (the gate fails on the unprovided ones)
                reports = _template_key_gaps(
                    label, template, set(source.bindings or {})
                )

        writes = _diff(fields, existing)
        if style_written:
            writes.update(_diff(style_fields, existing))
        # the template FK follows the style source whenever the style is
        # written: set for a bound row (also when the template row itself
        # is created in this run), cleared for an inline/external one
        target_id = (
            template.row.pk
            if template is not None and template.row is not None
            else None
        )
        template_fk_changes = style_written and (
            (
                template is not None
                and (
                    template.row is None
                    or existing is None
                    or existing.style_template_id != target_id
                )
            )
            or (
                template is None
                and existing is not None
                and existing.style_template_id is not None
            )
        )
        if style_written:
            # the fingerprint of the content the row carries after the run
            # — inline style, bindings, and the template it binds (S4)
            digest = binding.content_digest(
                binding.seeded_style_content(
                    style_fields["style"],
                    bindings,
                    template.key if template is not None else None,
                )
            )
            if existing is None or existing.seed_digest != digest:
                writes["seed_digest"] = digest

        # The document the row carries AFTER the run — what the
        # parameter-token rule reads: a parameter is linked only when that
        # document references its token (and what the gate validates the
        # links against). Written content is the seed's: an inline style,
        # or the template the row will bind (the stored one of a customized
        # template) bound with the planned bindings. Untouched content
        # stays the row's own — an inline style or a detached row's
        # document as stored; a bound row left untouched (customized
        # bindings, or re-bound by a curator) keeps its stored bindings but
        # serves its template AS IT IS AFTER THIS RUN: a template the run
        # rewrites may reference a parameter the stored document does not
        # yet (review SF2 — reading the stored document there failed the
        # gate and left only --force-styles, which drops the curator's
        # bindings).
        bound_after = template is not None and state != _DETACHED
        min_zoom, max_zoom = fields["min_zoom"], fields["max_zoom"]
        token_document: Any
        if style_written:
            token_document = (
                _bound_for_tokens(template, bindings, slug, min_zoom, max_zoom)
                if template is not None
                else source.style
            )
        elif existing is not None and stored_template is not None:
            after = templates.get((stored_template.slug, stored_template.profile))
            token_document = (
                _bound_for_tokens(
                    after, existing.style_bindings, slug, min_zoom, max_zoom
                )
                if after is not None
                else _stored_document(existing)
            )
        else:
            token_document = (
                _stored_document(existing) if existing is not None else None
            )
        referenced = (
            _referenced_parameters(token_document)
            if isinstance(token_document, dict)
            else set()
        )
        wanted = variant.get("parameters", parent.get("parameters", {}))
        existing_links = _linked_parameter_slugs(existing)
        parameter_slugs = {
            slug_ for slug_ in existing_links if slug_ in wanted or slug_ in referenced
        } | {slug_ for slug_ in wanted if slug_ in params and slug_ in referenced}
        if bound_after:
            # every parameter token the template of a bound row references
            # is linked — the bound document must resolve it
            parameter_slugs |= referenced & set(params)
        plan = _LayerPlan(
            variant=variant,
            parent=parent,
            slug=slug,
            spec=spec,
            profile=profile,
            existing=existing,
            source=source,
            fields=fields,
            style_fields=style_fields,
            state=state,
            writes=writes,
            style_written=style_written,
            template=template,
            bindings=bindings,
            reported_state=reported_state,
            schema_problems=schema_problems,
            anchor_problems=anchor_problems,
            reports=reports,
            template_fk_changes=template_fk_changes,
            wanted_parameters=wanted,
            parameter_slugs=parameter_slugs,
        )
        report.note_layer(plan)
        if plan.style_content_written:
            report.style_writes += 1
        return plan

    def _apply_layer(
        self,
        plan: _LayerPlan,
        params: dict[str, MapParameter],
        orgs: dict[str, Organization],
    ) -> tuple[int, int]:
        """Write one layer plan and sync its links — ``(created,
        updated)``, both 0 when nothing differed (no statement at all, so
        the row's ``modified`` stays). Runs after the gate and after every
        template was written."""
        legend = self._seed_legend(plan.slug)
        writes = dict(plan.writes)
        existing = plan.existing
        if plan.template_fk_changes:
            # bound → the (just written) template row; inline/external
            # again (a rollback) → cleared
            template = plan.template
            assert template is None or template.row is not None
            writes["style_template"] = template.row if template is not None else None
        if existing is None:
            layer = MapLayer.objects.create(
                # slug/spec are the lookup key (equal by construction on an
                # existing row); profile rides ``fields``
                slug=plan.slug,
                spec=plan.spec,
                **plan.fields,
                **plan.style_fields,
                style_template=writes.get("style_template"),
                seed_digest=str(writes.get("seed_digest", "")),
                legend=legend,
            )
            created, updated = 1, 0
        else:
            layer = existing
            if existing.legend != legend:
                writes["legend"] = legend
            if writes:
                _write_row(existing, writes)
                created, updated = 0, 1
            else:
                created, updated = 0, 0

        if plan.parent.get("fallback"):
            fallback = MapLayer.objects.filter(slug=plan.parent["fallback"]).first()
            if fallback and layer.fallback != fallback:
                layer.fallback = fallback
                layer.save(update_fields=["fallback"])
        # Parameter precedence: a variant's own ``parameters`` replace the
        # parent's list for that row — and a parameter is linked only when
        # the row's stored document references its token (``_plan_layer``).
        self._sync_parameters(
            layer, plan.wanted_parameters, plan.parameter_slugs, params
        )
        self._sync_categories(layer, plan.parent)
        self._sync_attributions(layer, plan.parent, orgs)
        self._sync_presence_layers(layer, plan.variant, plan.parent)
        return created, updated

    def _seed_layer(
        self,
        variant: dict[str, Any],
        parent: dict[str, Any],
        slots: dict[str, MapSlot],
        params: dict[str, MapParameter],
        orgs: dict[str, Organization],
        coverage: MapCoverage,
        templates: dict[tuple[str, str], _TemplatePlan] | None = None,
        *,
        force: bool = False,
    ) -> tuple[int, int]:
        """Plan, gate and write ONE row — the seed gate on a single
        definition (subset walker, rules version, styl, and for a bound
        row the template × binding document). A bound definition needs
        the seed's templates, which ``handle`` seeds first; a direct call
        plans them itself and requires them to exist."""
        if templates is None:
            templates = {plan.key: plan for plan in self._plan_templates(False)}
        plan = self._plan_layer(
            variant, parent, slots, params, coverage, templates, force, _SeedReport()
        )
        if plan.template is not None and plan.template.row is None:
            msg = (
                f"{plan.label}: binds style template {plan.template.label}, which "
                "does not exist yet — map_seed seeds its templates before the layers"
            )
            raise CommandError(msg)
        self._gate([], [plan])
        with transaction.atomic():
            return self._apply_layer(plan, params, orgs)

    # ── The gate: every style document about to be written ────────────

    def _gate(
        self, template_plans: list[_TemplatePlan], layer_plans: list[_LayerPlan]
    ) -> None:
        """TWO-PHASE validation (D9): every template definition and every
        template × binding document about to be written — plus every
        inline document about to be written — passes the profile's stack
        (structure, schema, parameter tokens, subset walker, styl, rules
        version) BEFORE the first style write, and every basemap
        definition's slot anchors name layers of its document
        (``_anchor_check``). Raises ``CommandError`` naming every
        problem; nothing style-related has been written."""
        problems: list[str] = []
        for template in template_plans:
            problems.extend(self._template_problems(template))
        covered: set[int] = {
            # every planned row whose template reference changes in this run
            # (style written, bound to another template or inline again):
            # still bound to its OLD template in the database, it is checked
            # against the one it binds AFTER the run — as a subject below —
            # never against the old template's new schema with its stored
            # bindings (confirmation review: a run that rewrote template A
            # and moved a row from A to B failed on a key only A gained).
            # Curator rows (not defined by the seed) are never pre-covered.
            plan.existing.pk
            for plan in layer_plans
            if plan.existing is not None and plan.template_fk_changes
        }
        # the links the run plans for every stored row it defines
        planned_links: dict[int, set[str]] = {
            plan.existing.pk: plan.parameter_slugs
            for plan in layer_plans
            if plan.existing is not None
        }
        for template in template_plans:
            document_written = template.document_written
            subjects = [
                plan
                for plan in layer_plans
                if plan.template is template
                and plan.state != _DETACHED
                and plan.bindings is not None
            ]
            for plan in subjects:
                problems.extend(plan.schema_problems)
                if plan.existing is not None:
                    covered.add(plan.existing.pk)
                if plan.style_written or document_written:
                    problems.extend(
                        self._bound_problems(
                            plan.label,
                            template,
                            plan.bindings or {},
                            plan.slug,
                            plan.fields["min_zoom"],
                            plan.fields["max_zoom"],
                            plan.parameter_slugs,
                        )
                    )
            if document_written and template.existing is not None:
                # rows bound to the stored template that the seed does not
                # define (curator rows): a template rewrite must not break
                # them either — the seed never edits their links, so a new
                # parameter token is the curator's to link (or the row's
                # to detach) before the run. A seed row a curator re-bound
                # here is checked against the links the run plans for it.
                others = template.existing.bound_layers.all()
                for row in others.exclude(pk__in=covered):
                    planned = planned_links.get(row.pk)
                    row_problems = self._bound_problems(
                        f"{row.slug} [{row.spec}/{row.profile}]",
                        template,
                        row.style_bindings or {},
                        row.slug,
                        row.min_zoom,
                        row.max_zoom,
                        planned
                        if planned is not None
                        else _linked_parameter_slugs(row),
                    )
                    problems.extend(
                        row_problems
                        if planned is not None
                        else [_with_curator_remedy(m) for m in row_problems]
                    )
            if not subjects and document_written:
                problems.extend(self._template_defaults_problems(template))
        for plan in layer_plans:
            problems.extend(plan.anchor_problems)
            if (
                plan.source.kind == _INLINE
                and plan.style_written
                and (plan.existing is None or "style" in plan.writes)
            ):
                problems.extend(self._inline_problems(plan))
        if problems:
            raise CommandError(
                "seed gate failed — nothing style-related was written:\n  - "
                + "\n  - ".join(problems)
            )

    def _template_problems(self, template: _TemplatePlan) -> list[str]:
        """Shape of a template definition about to be written: schema,
        declared keys, document shape, rules version."""
        if template.state == _CUSTOMIZED:
            return []  # the stored row was validated at its save
        label = f"template {template.label}"
        problems: list[str] = [
            f"{label}: {message}" for message in binding.schema_errors(template.schema)
        ]
        if not isinstance(template.document, dict):
            return [*problems, f"{label}: the document must be a JSON object"]
        undeclared = sorted(
            binding.binding_tokens(template.document)
            - binding.BUILTIN_BINDING_KEYS
            - binding.declared_binding_keys(template.schema)
        )
        if undeclared:
            problems.append(
                f"{label}: undeclared binding key(s) "
                + ", ".join("{{layer." + key + "}}" for key in undeclared)
            )
        version = str(template.fields["version"])
        if not version:
            problems.append(f"{label}: templates need a rules version")
        elif not VERSION_RE.match(version):
            problems.append(f"{label}: malformed rules version {version!r}")
        return problems

    def _template_defaults_problems(self, template: _TemplatePlan) -> list[str]:
        """A template no seed row binds: bound with the schema defaults it
        must still be a valid document (skipped with a notice when a
        required key has no default — the seed's rows re-validate)."""
        try:
            bound = binding.bind_style(
                template.document,
                binding.effective_values(
                    template.schema,
                    None,
                    binding.builtin_binding_values(template.key[0], 0.0, 24.0),
                ),
            )
        except binding.MissingBindingError:
            self.stdout.write(
                f"  ℹ template {template.label}: no seed row binds it and a "
                "required key has no default — defaults-only validation skipped"
            )
            return []
        except binding.BindingError as exc:
            return [f"template {template.label}: {exc}"]
        return [
            f"template {template.label}: {message}"
            for message in _document_problems(
                bound,
                profile=template.profile,
                styl_ignored=template.styl_ignored,
                parameter_slugs=None,
            )
        ]

    def _bound_problems(
        self,
        label: str,
        template: _TemplatePlan,
        bindings: dict[str, Any],
        slug: str,
        min_zoom: float | None,
        max_zoom: float | None,
        parameter_slugs: set[str],
    ) -> list[str]:
        """One template × binding document: the schema checks, the
        forwarded-params rule on ``tile_extra_params``, the bound document
        through the profile's stack — every message names the row and the
        template (``row ← template``)."""
        label = f"{label} ← {template.label}"
        problems: list[str] = [
            f"{label}: {message}"
            for message in binding.binding_schema_errors(template.schema, bindings)
        ]
        values = binding.effective_values(
            template.schema,
            bindings,
            binding.builtin_binding_values(slug, min_zoom, max_zoom),
        )
        if "tile_extra_params" in binding.declared_binding_keys(template.schema):
            problem = lib.tile_extra_params_problem(values.get("tile_extra_params"))
            if problem is not None:
                problems.append(f"{label}: tile_extra_params {problem}")
        # the density hooks (openspec poi-density-rank): the extra-fields
        # binding, and every filter / sort key reading isolation_m tied to
        # the field and the floor — the same rule as MapLayer.clean()
        problems.extend(
            f"{label}: {message}"
            for message in lib.tile_extra_fields_binding_problems(
                template.document, values
            )
        )
        try:
            bound = binding.bind_style(template.document, values)
        except binding.BindingError as exc:
            problems.append(f"{label}: cannot be bound: {exc}")
        else:
            problems.extend(
                f"{label}: {message}"
                for message in _document_problems(
                    bound,
                    profile=template.profile,
                    styl_ignored=template.styl_ignored,
                    parameter_slugs=parameter_slugs,
                )
            )
        return problems

    def _inline_problems(self, plan: _LayerPlan) -> list[str]:
        """An inline document about to be written — today's seed gate:
        rules version, subset walker (``profile=subset``), styl."""
        if not plan.style_fields["version"]:
            return [f"{plan.label}: inline styles need a rules version"]
        style = plan.style_fields["style"]
        if style is None:
            return []
        return [
            f"{plan.label}: {message}"
            for message in _document_problems(
                style,
                profile=plan.profile,
                styl_ignored=_ignored_list(plan.style_fields["styl_ignored_rules"]),
                parameter_slugs=None,
            )
        ]

    def _sync_presence_layers(
        self,
        layer: MapLayer,
        variant: dict[str, Any],
        parent: dict[str, Any],
    ) -> None:
        """Set the basemap→presence M2M from the entry's slug refs.

        Explicit opt-in (owner 2026-11-24): entries WITHOUT the key
        keep their current wiring untouched (admin-edited links
        survive re-seeds); entries WITH the key set it exactly —
        the empty list means "no presences" (raster/external
        basemaps stay clean).
        """
        wanted_slugs = variant.get("presence_layers", parent.get("presence_layers"))
        if wanted_slugs is None:
            return
        current = set(layer.presence_layers.values_list("pk", flat=True))
        targets = set(
            MapLayer.objects.filter(
                role=MapLayer.Role.presence, slug__in=wanted_slugs
            ).values_list("pk", flat=True)
        )
        if current == targets:
            return
        layer.presence_layers.set(targets)

    def _seed_legend(self, slug: str) -> MapLegend | None:
        """Create/update the slug-level legend (shared by all variants)."""
        definition = LEGENDS.get(slug)
        if definition is None:
            existing = MapLayer.objects.filter(slug=slug).first()
            return existing.legend if existing else None

        legend = MapLayer.objects.filter(slug=slug).first()
        legend = (
            legend.legend if legend and legend.legend else MapLegend.objects.create()
        )
        if legend.title != definition.get(
            "title", ""
        ) or legend.description != definition.get("description", ""):
            MapLegend.objects.filter(pk=legend.pk).update(
                title=definition.get("title", ""),
                description=definition.get("description", ""),
            )

        wanted_sections = definition.get("sections", [])
        existing_section_ids = set()
        for order, section_def in enumerate(wanted_sections):
            category = None
            if section_def.get("category"):
                from django.db.models import Count

                from server.apps.categories.models import Category

                # Root match first, else the SUBTREE GROUP: slugs collide
                # across branches (e.g. 'restaurant' exists as the amenity
                # child with the kind children AND as a stray leaf) — the
                # group for a legend is the category that HAS children.
                candidates = Category.objects.filter(
                    slug=section_def["category"]
                ).annotate(child_count=Count("children"))
                category = candidates.filter(parent__isnull=True).first() or max(
                    candidates, key=lambda c: c.child_count, default=None
                )
            section, _ = MapLegendSection.objects.update_or_create(
                legend=legend,
                order=order,
                defaults={
                    "title": section_def.get("title", ""),
                    "description": section_def.get("description", ""),
                    "type": section_def.get("type", "symbol_detailed"),
                    "category": category,
                },
            )
            existing_section_ids.add(section.pk)
            for item_order, item_def in enumerate(section_def.get("items", [])):
                MapLegendItem.objects.update_or_create(
                    section=section,
                    order=item_order,
                    defaults={
                        "label": item_def.get("label", ""),
                        "description": item_def.get("description", ""),
                        "color": item_def.get("color", ""),
                        "width": item_def.get("width", ""),
                        "icon": item_def.get("icon", ""),
                    },
                )
        # Drop surplus seeded sections beyond the wanted list
        for section in legend.sections.all():
            if section.pk not in existing_section_ids and section.order >= len(
                wanted_sections
            ):
                section.delete()

        for order, link_def in enumerate(definition.get("links", [])):
            link = self._external_link(link_def["name"], link_def["url"])
            MapLegendLink.objects.update_or_create(
                legend=legend, link=link, defaults={"order": order}
            )
        return legend

    @staticmethod
    def _external_link(name: str, url: str) -> ExternalLink:
        """Get-or-create an external link by URL (stable identifier)."""
        import hashlib

        identifier = hashlib.sha256(url.encode()).hexdigest()[:10]
        # only a changed link is saved — ``ExternalLink.save()`` re-runs the
        # URL health check (an HTTP HEAD) on every call
        return _upsert(
            ExternalLink.objects,
            {"url": url},
            {"identifier": identifier, "label": name},
        )

    def _sync_parameters(
        self,
        layer: MapLayer,
        wanted: dict[str, Any],
        parameter_slugs: set[str],
        params: dict[str, MapParameter],
    ) -> None:
        """Bring the layer's parameter links to ``parameter_slugs`` — the
        planned set (token rule, ``_plan_layer``): a wanted parameter is
        linked only when the row's stored document references its token,
        and a link whose token the stored document references is never
        removed (the old sync deleted every link outside the seed list,
        which would strip a working control from a customized row that
        does use it)."""
        existing = {
            link.parameter.slug: link
            for link in MapLayerParameter.objects.filter(layer=layer).select_related(
                "parameter"
            )
        }
        for param_slug in sorted(parameter_slugs - set(existing)):
            parameter = (
                params.get(param_slug)
                or MapParameter.objects.filter(slug=param_slug).first()
            )
            if parameter is None:
                continue
            MapLayerParameter.objects.create(
                layer=layer,
                parameter=parameter,
                default_override=wanted.get(param_slug),
            )
        for param_slug, link in existing.items():
            if param_slug not in parameter_slugs:
                link.delete()

    def _sync_categories(self, layer: MapLayer, parent: dict[str, Any]) -> None:
        from server.apps.categories.models import Category

        wanted = parent.get("categories", [])
        existing = {
            (link.category.slug, link.use): link
            for link in MapLayerCategory.objects.filter(layer=layer)
        }
        keep: set[tuple[str, str]] = set()
        for entry in wanted:
            # Dot-notation entries resolve exactly; bare slugs may be
            # ambiguous (colliding strays) — prefer the root match, else
            # the subtree GROUP (the category carrying the kind children),
            # mirroring _seed_legend's disambiguation.
            lookup = (
                entry["slug"] if "." in entry["slug"] else entry["slug"].split(".")[-1]
            )
            candidates = Category.objects.filter(slug=lookup).annotate(
                child_count=Count("children")
            )
            category = candidates.filter(parent__isnull=True).first() or max(
                candidates, key=lambda c: c.child_count, default=None
            )
            if category is None:
                self.stdout.write(
                    self.style.WARNING(
                        f"  ⚠ Category {entry['slug']!r} not found — skipping "
                        f"(seed categories first)"
                    )
                )
                continue
            key = (category.slug, entry["use"])
            keep.add(key)
            if key not in existing:
                MapLayerCategory.objects.create(
                    layer=layer,
                    category=category,
                    use=entry["use"],
                    order=entry.get("order", 0),
                )
        for key, link in existing.items():
            if key not in keep:
                link.delete()

    def _sync_attributions(
        self, layer: MapLayer, parent: dict[str, Any], orgs: dict[str, Organization]
    ) -> None:
        wanted = parent.get("attributions", [])
        existing = {
            link.organization.slug: link
            for link in MapLayerAttribution.objects.filter(layer=layer)
        }
        for idx, org_slug in enumerate(wanted):
            org = orgs.get(org_slug)
            if org is None:
                continue
            if org_slug not in existing:
                MapLayerAttribution.objects.create(
                    layer=layer, organization=org, order=idx
                )
        for org_slug, link in existing.items():
            if org_slug not in wanted:
                link.delete()
