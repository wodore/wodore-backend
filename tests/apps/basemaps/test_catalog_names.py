"""The map layer catalog serves its names in the request language.

``GET /v1/map/layers`` renders ``name`` (and ``description``) through
modeltrans under ``override(lang)`` — ``name_i18n or name``. The rows the
seed owns carry their German name in the base column (the master data:
``LANGUAGE_CODE``) and en/fr/it in ``i18n``; a row without a translation
serves the base name through the project-wide fallback chain
(``MODELTRANS_FALLBACK``). Bug report 2026-12-31: the seed wrote English
into the base column only, so every language got English.
"""

from __future__ import annotations

from typing import Any

import pgtrigger
import pytest

from django.conf import settings
from django.core.cache import cache
from django.core.management import call_command
from django.test import Client

from server.apps.basemaps.api import (
    CATALOG_VERSION_CACHE_KEY,
    _layer_version,
    catalog_version,
)
from server.apps.basemaps.management.commands import map_seed
from server.apps.basemaps.models import MapLayer
from server.apps.basemaps.seed_lib import AMENITY_OVERLAYS

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _clean_cache():
    """No catalog state from the previous test.

    The catalog version memo (10 s) and the rendered bodies (keyed by
    ETag, 24 h) live in the process-local cache and outlive a test's
    rolled-back transaction: two tests that change the rows and request
    the same URLs back to back would otherwise serve the earlier test's
    memoized version — and with it its cached body — within the memo's
    TTL (the endpoint's documented freshness bound, not a staleness
    bug). Same hygiene as ``test_layer_icons._entries``.
    """
    cache.clear()
    yield


#: The master language of the base column — the language whose name is
#: NOT a translation (the ``AMENITY_NAMES`` keys rely on it).
MASTER = settings.LANGUAGE_CODE
TRANSLATED = ("en", "fr", "it")
FIELDS = "fields[map_layers]=slug,name,description"

#: Names pinned literally (German as reported missing, English as shipped
#: before the fix) — a language mix-up in the seed must not pass on the
#: seed's own say-so.
EXPECTED_NAMES: dict[str, dict[str, str]] = {
    "accommodations": {
        "de": "Unterkünfte",
        "en": "Accommodations",
        "fr": "Hébergements",
        "it": "Alloggi",
    },
    "huts": {"de": "Hütten", "en": "Huts", "fr": "Cabanes", "it": "Rifugi"},
    "restaurant": {
        "de": "Restaurants",
        "en": "Restaurants",
        "fr": "Restaurants",
        "it": "Ristoranti",
    },
    "health_and_emergency": {
        "de": "Gesundheit & Notfall",
        "en": "Health & emergency",
        "fr": "Santé & urgences",
        "it": "Salute & emergenze",
    },
    "outdoor_services": {
        "de": "Outdoor-Dienste",
        "en": "Outdoor services",
        "fr": "Services plein air",
        "it": "Servizi outdoor",
    },
    "groceries": {
        "de": "Lebensmittel",
        "en": "Groceries",
        "fr": "Alimentation",
        "it": "Alimentari",
    },
    "automotive": {
        "de": "Auto & Verkehr",
        "en": "Automotive",
        "fr": "Auto & trafic",
        "it": "Auto e traffico",
    },
    "transport-stops": {
        "de": "Öffentlicher Verkehr",
        "en": "Public transport stops",
        "fr": "Transports publics",
        "it": "Trasporto pubblico",
    },
    "ch.swisstopo.swisstlm3d-wanderwege": {
        "de": "Wanderwege",
        "en": "Hiking trails",
        "fr": "Sentiers de randonnée",
        "it": "Sentieri escursionistici",
    },
    "wd-outdoor-base-mtk-hill": {
        "de": "Wodore Outdoor",
        "en": "Wodore Outdoor",
        "fr": "Wodore Plein air",
        "it": "Wodore Outdoor",
    },
    "world-topo": {
        "de": "Welt Topo",
        "en": "World Topo",
        "fr": "Topo monde",
        "it": "Topo mondo",
    },
}

#: Rows a bare test database always serves (no registry token to resolve,
#: or one the seed's registry entries settle) — the localized catalog is
#: not allowed to lose any of them.
ALWAYS_SERVED = (
    "huts",
    "accommodations",
    *AMENITY_OVERLAYS,
    "transport-stops",
    "ch.swisstopo.swisstlm3d-wanderwege",
    "mtb",
    "cycling",
    "slopes",
    "ch.swisstopo-karto.skitouren",
    "ch.swisstopo.schneeschuhwandern",
    "ch.swisstopo.hangneigung-ueber_30",
    "wildruhe_und_jagdbann",
    "ch.bafu.alpweiden-herdenschutzhunde",
    "wd-outdoor-base-mtk-hill",
    "world-topo",
    "world-satellite-hybrid",
)


def _catalog_definitions() -> dict[str, dict[str, Any]]:
    """The seed's overlay and basemap entries by slug — the catalog rows."""
    return {
        entry["slug"]: entry
        for entry in map_seed.LAYERS
        if entry["role"] in (MapLayer.Role.overlay, MapLayer.Role.basemap)
    }


def _expected_name(entry: dict[str, Any], lang: str) -> str:
    """What a request in ``lang`` serves for a fully translated row."""
    return entry["name"] if lang == MASTER else entry["i18n"][f"name_{lang}"]


def _served_names(response: Any) -> dict[str, str]:
    return {entry["slug"]: entry["name"] for entry in response.json()["data"]}


def _names(client: Client, query: str = "") -> dict[str, str]:
    response = client.get(f"/v1/map/layers?{FIELDS}{query}")
    assert response.status_code == 200, response.content
    return _served_names(response)


def _fresh_catalog_version() -> str:
    """``catalog_version()`` without its memo (the 10 s freshness bound)."""
    cache.delete(CATALOG_VERSION_CACHE_KEY)
    return catalog_version()


# ── the seed carries the translations ─────────────────────────────────


def test_master_language_is_german() -> None:
    """The premise of the seed's name tables: the base column is German."""
    assert MASTER == "de"


def test_seed_entries_carry_a_name_in_every_language() -> None:
    definitions = _catalog_definitions()
    assert definitions, "no overlay/basemap entries in the seed"
    for slug, entry in definitions.items():
        assert entry["name"], slug
        i18n = entry["i18n"]
        for lang in TRANSLATED:
            assert i18n.get(f"name_{lang}"), (slug, lang)
        # the master language lives in the base column — a ``name_de``
        # key would never be read (modeltrans serves the column for it)
        assert f"name_{MASTER}" not in i18n, slug
        assert set(i18n) == {f"name_{lang}" for lang in TRANSLATED}, slug
    for slug, names in EXPECTED_NAMES.items():
        entry = definitions[slug]
        assert entry["name"] == names[MASTER], slug
        assert {lang: entry["i18n"][f"name_{lang}"] for lang in TRANSLATED} == {
            lang: names[lang] for lang in TRANSLATED
        }, slug


def test_amenity_names_cover_exactly_the_poi_overlays() -> None:
    assert set(map_seed.AMENITY_NAMES) == set(AMENITY_OVERLAYS)
    for family, names in map_seed.AMENITY_NAMES.items():
        assert set(names) == {"de", "fr", "it"}, family
        assert all(names.values()), family
        # the English name stays the spec's (it words the legend and
        # the filter label too)
        entry = _catalog_definitions()[family]
        assert entry["i18n"]["name_en"] == AMENITY_OVERLAYS[family].name, family


def test_seed_writes_the_names_and_translations() -> None:
    call_command("map_seed", verbosity=0)
    definitions = _catalog_definitions()
    rows = MapLayer.objects.filter(slug__in=definitions).exclude(
        role=MapLayer.Role.presence
    )
    assert rows
    for row in rows:
        entry = definitions[row.slug]
        assert row.name == entry["name"], row
        assert row.i18n == entry["i18n"], row
        # what the API reads under each language
        for lang in TRANSLATED:
            assert getattr(row, f"name_{lang}") == entry["i18n"][f"name_{lang}"]


def test_reseed_rewrites_nothing() -> None:
    """The translations are seed-owned data like the name: an unchanged
    row is not written (``modified`` stays — no ``?v=`` token rotates)."""
    call_command("map_seed", verbosity=0)
    before = {row.pk: row.modified for row in MapLayer.objects.all()}
    call_command("map_seed", verbosity=0)
    assert {row.pk: row.modified for row in MapLayer.objects.all()} == before


def test_seed_reclaims_a_stale_translation() -> None:
    """A German-only row from before the fix (English in the base column,
    no translations) is rewritten by the next seed run."""
    call_command("map_seed", verbosity=0)
    row = MapLayer.objects.get(slug="accommodations", profile="full")
    untranslated: dict[str, str] = {}
    row.name, row.i18n = "Accommodations", untranslated
    row.save()
    call_command("map_seed", verbosity=0)
    row.refresh_from_db()
    assert row.name == "Unterkünfte"
    assert row.i18n == {
        "name_en": "Accommodations",
        "name_fr": "Hébergements",
        "name_it": "Alloggi",
    }


def test_untranslated_rows_stay_untranslated() -> None:
    """The presence rows (composition internals, never in the catalog)
    carry no translations — and a stray one is reclaimed like any other
    seed-owned value."""
    call_command("map_seed", verbosity=0)
    presence = MapLayer.objects.filter(role=MapLayer.Role.presence)
    assert presence
    assert all(row.i18n is None for row in presence)
    row = presence.first()
    assert row is not None
    MapLayer.objects.filter(pk=row.pk).update(i18n={"name_en": "stray"})
    call_command("map_seed", verbosity=0)
    row.refresh_from_db()
    assert row.i18n is None


# ── the catalog serves them ───────────────────────────────────────────


def test_catalog_serves_the_names_per_language(client: Client) -> None:
    call_command("map_seed", verbosity=0)
    definitions = _catalog_definitions()
    for lang in (MASTER, *TRANSLATED):
        names = _names(client, f"&lang={lang}")
        assert set(ALWAYS_SERVED) <= set(names), (lang, set(ALWAYS_SERVED) - set(names))
        for slug, name in names.items():
            assert name == _expected_name(definitions[slug], lang), (slug, lang)
        for slug, expected in EXPECTED_NAMES.items():
            assert names[slug] == expected[lang], (slug, lang)


def test_english_is_the_default_request_language(client: Client) -> None:
    call_command("map_seed", verbosity=0)
    assert _names(client) == _names(client, "&lang=en")
    assert _names(client)["accommodations"] == "Accommodations"


def test_language_switch_never_reuses_another_languages_body(
    client: Client,
) -> None:
    """Rendered bodies are cached per ETag, and ``lang`` is in the ETag:
    the same process serves de → en → fr → de back to back without a
    cached body leaking across languages (the last de body is the cached
    first one — the cache works, per language)."""
    call_command("map_seed", verbosity=0)
    first = client.get(f"/v1/map/layers?{FIELDS}&lang=de")
    etags = {"de": first.headers["ETag"]}
    bodies = {"de": first.content}
    served = {"de": _served_names(first)}
    for lang in TRANSLATED:
        response = client.get(f"/v1/map/layers?{FIELDS}&lang={lang}")
        etags[lang] = response.headers["ETag"]
        bodies[lang] = response.content
        served[lang] = _served_names(response)
        assert served[lang], lang
    assert len(set(etags.values())) == len(etags)
    again = client.get(f"/v1/map/layers?{FIELDS}&lang=de")
    assert again.headers["ETag"] == etags["de"]
    assert again.content == bodies["de"]
    for slug in ("accommodations", "huts", "health_and_emergency"):
        assert len({served[lang][slug] for lang in served}) >= 3, slug
    assert served["de"]["accommodations"] == "Unterkünfte"
    assert served["en"]["accommodations"] == "Accommodations"


def test_detail_serves_the_name_per_language(client: Client) -> None:
    call_command("map_seed", verbosity=0)
    etags = {}
    for lang in (MASTER, *TRANSLATED):
        response = client.get(f"/v1/map/layers/accommodations?lang={lang}")
        assert response.status_code == 200, response.content
        assert response.json()["name"] == EXPECTED_NAMES["accommodations"][lang]
        etags[lang] = response.headers["ETag"]
    assert len(set(etags.values())) == len(etags)
    # a revalidation is per language too: the German ETag does not
    # answer 304 for the English document
    english = client.get(
        "/v1/map/layers/accommodations?lang=en", HTTP_IF_NONE_MATCH=etags["de"]
    )
    assert english.status_code == 200
    assert english.json()["name"] == "Accommodations"
    german = client.get(
        "/v1/map/layers/accommodations?lang=de", HTTP_IF_NONE_MATCH=etags["de"]
    )
    assert german.status_code == 304


def test_martin_parity_catalog_serves_the_names_per_language(
    client: Client,
) -> None:
    call_command("map_seed", verbosity=0)
    for lang in (MASTER, *TRANSLATED):
        response = client.get(f"/v1/map/catalog?lang={lang}")
        assert response.status_code == 200, response.content
        assert (
            response.json()["styles"]["accommodations"]["name"]
            == (EXPECTED_NAMES["accommodations"][lang])
        )


# ── fallbacks ─────────────────────────────────────────────────────────


def _bare_layer(slug: str, name: str, i18n: dict[str, str] | None = None) -> MapLayer:
    return MapLayer.objects.create(
        slug=slug,
        role=MapLayer.Role.overlay,
        name=name,
        i18n=i18n or {},
        spec="medium",
        profile="full",
        style_url=f"https://example.org/{slug}.json",
    )


def test_a_row_without_translations_serves_its_name_in_every_language(
    client: Client,
) -> None:
    """A curator-added row: the base name is all there is — never an
    empty name."""
    _bare_layer("zz-bare", "Nur der Name")
    for lang in (MASTER, *TRANSLATED):
        names = _names(client, f"&lang={lang}")
        assert names["zz-bare"] == "Nur der Name", lang


def test_fallback_follows_the_project_wide_chain(client: Client) -> None:
    """A row with one translation serves it in that language and the base
    name everywhere else — ``MODELTRANS_FALLBACK`` reaches the German
    master before a sibling language."""
    _bare_layer("zz-partly", "Basisname", {"name_en": "English only"})
    for lang in (MASTER, "fr", "it"):
        assert _names(client, f"&lang={lang}")["zz-partly"] == "Basisname", lang
    assert _names(client, "&lang=en")["zz-partly"] == "English only"


# ── the version inputs fold the served text ───────────────────────────


def test_layer_version_folds_the_served_name_as_content() -> None:
    """A translation edit rotates the detail ETag input — with the row's
    ``modified`` pinned, i.e. independently of the timestamp trigger."""
    call_command("map_seed", verbosity=0)
    row = MapLayer.objects.get(slug="huts", profile="full")
    before = _layer_version("huts")
    with pgtrigger.ignore(*map_seed._modified_trigger_uris(MapLayer)):
        MapLayer.objects.filter(pk=row.pk).update(
            i18n={**row.i18n, "name_fr": "Cabânes"}
        )
    row.refresh_from_db()
    renamed = _layer_version("huts")
    assert renamed != before
    with pgtrigger.ignore(*map_seed._modified_trigger_uris(MapLayer)):
        MapLayer.objects.filter(pk=row.pk).update(name="Hütten & Biwaks")
    assert _layer_version("huts") != renamed


def test_catalog_version_folds_the_served_names_as_content() -> None:
    call_command("map_seed", verbosity=0)
    before = _fresh_catalog_version()
    row = MapLayer.objects.get(slug="huts", profile="full")
    with pgtrigger.ignore(*map_seed._modified_trigger_uris(MapLayer)):
        MapLayer.objects.filter(pk=row.pk).update(
            i18n={**row.i18n, "name_it": "Bivacchi"}
        )
    row.refresh_from_db()
    assert _fresh_catalog_version() != before


def test_a_translation_edit_rotates_the_served_catalog(client: Client) -> None:
    """End to end, through the stored shape the admin form produces: the
    French document gets a new ETag and the new name, not the cached
    pre-edit body; the German one keeps its name. The catalog version is
    memoized for ``CATALOG_VERSION_TTL`` (an edit shows on the reload
    after it expires) — the memo is dropped here as that expiry would."""
    call_command("map_seed", verbosity=0)
    french = client.get(f"/v1/map/layers?{FIELDS}&lang=fr")
    german = client.get(f"/v1/map/layers?{FIELDS}&lang=de")
    row = MapLayer.objects.get(slug="accommodations", profile="full")
    row.i18n = {**row.i18n, "name_fr": "Logements"}
    row.save()
    _fresh_catalog_version()
    edited = client.get(f"/v1/map/layers?{FIELDS}&lang=fr")
    assert edited.headers["ETag"] != french.headers["ETag"]
    assert _served_names(edited)["accommodations"] == "Logements"
    same = client.get(f"/v1/map/layers?{FIELDS}&lang=de")
    assert same.headers["ETag"] != german.headers["ETag"]  # the row changed
    assert _served_names(same)["accommodations"] == "Unterkünfte"
