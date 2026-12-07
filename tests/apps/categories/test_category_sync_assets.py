"""category_sync_assets: pack-owned glyphs, credits and colors — safely.

The production hop that turns ``assets/`` SVGs into ``Symbol`` rows.
Regression coverage from the reviews of the first Temaki-pack sync:

* the credit follows the *bytes*: a row is credited only once it holds the
  pack's (sanitized) asset — a plain sync uploads changed glyphs for rows a
  pack owns, so placeholders are replaced, never merely relabelled;
* only a kind's file in its group and a contract group node's own glyph own
  a row; fallbacks (a group glyph standing in for a kind, ``generic.svg``)
  are linked but never written over a row — shared rows such as ``parking``
  (transport artwork, also linked from ``automotive``) and
  ``accommodation.restaurant`` stay what their owning pack made them;
* two packs may ship one row only with identical glyphs; different glyphs
  abort the sync instead of silently picking a winner;
* superseded files stay in storage (cached responses still reference them);
* colors travel with the credits and reach the owning group only; a broken
  ``credits.json`` fails loud.
"""

from __future__ import annotations

import io
import re
from pathlib import Path

import pytest
from pytest_django import Settings

from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.core.management import call_command
from django.core.management.base import CommandError

from server.apps.categories.credits import write_credits
from server.apps.categories.management.commands.category_sync_assets import Command
from server.apps.categories.models import Category
from server.apps.licenses.models import License
from server.apps.symbols.models import Symbol
from server.apps.symbols.svg import sanitize_svg

DIRTY = (
    b'<svg xmlns:ns0="http://www.w3.org/2000/svg" viewBox="0 0 24 24">'
    b'<ns0:path d="M0 0h24v24H0z"/></svg>'
)
GROUP_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24">'
    '<circle cx="12" cy="12" r="6"/></svg>'
)
ATM_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24">'
    '<rect x="4" y="4" width="16" height="16"/></svg>'
)
OTHER_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24">'
    '<path d="M2 2l20 20-20 0z"/></svg>'
)

CC_BY_PLUG = {
    "spdx": "CC-BY-4.0",
    "name": "Creative Commons Attribution 4.0 International",
    "url": "https://creativecommons.org/licenses/by/4.0/",
    "author": "Fonticons, Inc. (Font Awesome Free)",
    "author_url": "https://fontawesome.com",
    "source": "https://github.com/FortAwesome/Font-Awesome/blob/6.7.2/svgs/solid/plug.svg",
    "source_ref": "6.7.2",
    "source_ident": "fas-solid:plug",
}
CC0_ATM = {
    "spdx": "CC0-1.0",
    "name": "CC0 1.0 Universal",
    "url": "https://creativecommons.org/publicdomain/zero/1.0/",
    "author": "Temaki contributors",
    "author_url": "https://github.com/rapideditor/temaki",
    "source": "https://github.com/rapideditor/temaki/blob/f2bb538/icons/atm.svg",
    "source_ref": "f2bb538",
    "source_ident": "temaki:atm",
}


def _entry(license: dict[str, str], color: str | None = None) -> dict[str, object]:
    entry: dict[str, object] = {"license": license}
    if color is not None:
        entry["color"] = color
    return entry


def _credits(icons: dict[str, object]) -> dict[str, object]:
    return {"schema": 1, "license": CC0_ATM, "icons": icons}


@pytest.fixture(autouse=True)
def _tmp_media(settings: Settings, tmp_path: Path):
    """Keep symbol SVG files out of the repo checkout."""
    settings.MEDIA_ROOT = tmp_path / "media"


@pytest.fixture
def license_(db: None) -> License:
    _ = db  # pytest-django DB gate for this fixture
    return License.objects.create(slug="test-license", name="Test")


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def _dirty_svg(tmp_path: Path) -> Path:
    path = tmp_path / "hut.svg"
    path.write_bytes(DIRTY)
    return path


def _command() -> Command:
    out, err = io.StringIO(), io.StringIO()
    return Command(stdout=out, stderr=err)


def _stored_bytes(slug: str, style: str = "color") -> bytes:
    symbol = Symbol.objects.get(slug=slug, style=style)
    return symbol.svg_file.read()


def _run(assets: Path, *args: str) -> str:
    out = io.StringIO()
    call_command(
        "category_sync_assets",
        "--assets-dir",
        str(assets),
        "--styles",
        "mono",
        *args,
        stdout=out,
    )
    return out.getvalue()


def _count(out: str, label: str, n: int) -> bool:
    return re.search(rf"{label}:\s+{n}\b", out) is not None


# --- stored bytes are always the sanitized asset ------------------------------


def test_created_symbol_stores_sanitized_svg(license_: License, tmp_path: Path) -> None:
    symbol, created = _command()._get_or_create_symbol(
        _dirty_svg(tmp_path), "color", "hut", license_, dry_run=False
    )

    assert symbol is not None and created
    stored = _stored_bytes("hut")
    assert b"ns0" not in stored
    assert stored.startswith(b'<svg xmlns="http://www.w3.org/2000/svg"')


def test_force_update_sanitizes_stored_svg(license_: License, tmp_path: Path) -> None:
    """Symbols already carrying dirty bytes (synced before the fix) are
    cleaned by the next run."""
    symbol = Symbol(slug="hut", style="color", search_text="hut", license=license_)
    symbol.svg_file.save("color__hut.svg", ContentFile(DIRTY), save=True)
    assert b"ns0" in _stored_bytes("hut")

    updated, created = _command()._get_or_create_symbol(
        _dirty_svg(tmp_path), "color", "hut", license_, dry_run=False, force=True
    )

    assert updated is not None and not created
    stored = _stored_bytes("hut")
    assert b"ns0" not in stored
    assert stored.startswith(b'<svg xmlns="http://www.w3.org/2000/svg"')


# --- the credit follows the bytes ---------------------------------------------


def test_created_symbol_takes_license_and_credit_from_the_pack(
    license_: License, tmp_path: Path
) -> None:
    asset = tmp_path / "plug.svg"
    asset.write_text(ATM_SVG)
    symbol, created = _command()._get_or_create_symbol(
        asset, "color", "plug", license_, dry_run=False, credit=_entry(CC_BY_PLUG)
    )

    assert symbol is not None and created
    symbol.refresh_from_db()
    assert symbol.license.slug == "cc-by-4.0"  # the registry slug of CC-BY-4.0
    assert symbol.license.attribution_required is True  # CC BY wants credit
    assert symbol.license.no_commercial is False
    assert symbol.license.name == "CC BY 4.0"  # short form fits License.name
    assert symbol.author == "Fonticons, Inc. (Font Awesome Free)"
    assert symbol.author_url == "https://fontawesome.com"
    assert symbol.source_url == CC_BY_PLUG["source"]
    assert symbol.source_ident == "fas-solid:plug"
    assert _stored_bytes("plug") == sanitize_svg(ATM_SVG.encode())

    # the license row is found again, not duplicated, and left untouched
    _symbol2, created2 = _command()._get_or_create_symbol(
        tmp_path / "plug.svg",
        "mono",
        "plug",
        license_,
        dry_run=False,
        credit=_entry(CC_BY_PLUG),
    )
    assert created2
    assert License.objects.filter(slug="cc-by-4.0").count() == 1


def test_created_symbol_without_credit_keeps_the_legacy_license(
    license_: License, tmp_path: Path
) -> None:
    symbol, created = _command()._get_or_create_symbol(
        _dirty_svg(tmp_path), "color", "hut", license_, dry_run=False
    )

    assert symbol is not None and created
    assert symbol.license == license_
    assert symbol.author in ("", None) and symbol.source_ident in ("", None)


def test_changed_bytes_are_uploaded_by_a_plain_sync(
    license_: License, tmp_path: Path
) -> None:
    """A row still holding placeholder bytes is never merely relabelled —
    the pack's glyph goes in first, then the credit."""
    stale, _created = _command()._get_or_create_symbol(
        _dirty_svg(tmp_path), "mono", "atm", license_, dry_run=False
    )
    assert stale is not None
    assert _stored_bytes("atm", "mono") != sanitize_svg(ATM_SVG.encode())

    asset = tmp_path / "atm.svg"
    asset.write_text(ATM_SVG)
    updated, created, _changed = _command()._sync_owned_symbol(
        asset, "mono", "atm", license_, dry_run=False, credit=_entry(CC0_ATM)
    )

    assert updated is not None and not created
    updated.refresh_from_db()
    stored = updated.svg_file.name
    assert stored is not None
    assert stored.startswith("symbols/mono__atm_")  # upload_to is honored
    assert _stored_bytes("atm", "mono") == sanitize_svg(ATM_SVG.encode())
    assert updated.license.slug == "cc-zero-1.0"
    assert updated.author == "Temaki contributors"

    # identical bytes: nothing to re-save; --force is a no-op with hashed storage
    name = updated.svg_file.name
    _command()._sync_owned_symbol(
        asset,
        "mono",
        "atm",
        license_,
        dry_run=False,
        force=True,
        credit=_entry(CC0_ATM),
    )
    updated.refresh_from_db()
    assert updated.svg_file.name == name

    # dry run reports, writes nothing
    asset.write_text(OTHER_SVG)
    out = io.StringIO()
    command = Command(stdout=out, stderr=io.StringIO())
    command._get_or_create_symbol(asset, "mono", "atm", license_, dry_run=True)
    assert "Would update glyph: atm (mono)" in out.getvalue()
    updated.refresh_from_db()
    assert _stored_bytes("atm", "mono") == sanitize_svg(ATM_SVG.encode())


def test_apply_attribution_repairs_a_stale_stamp(
    license_: License, tmp_path: Path
) -> None:
    symbol, _created = _command()._get_or_create_symbol(
        _dirty_svg(tmp_path), "color", "atm", license_, dry_run=False
    )
    assert symbol is not None
    assert symbol.license == license_

    command = _command()
    # dry run reports, writes nothing (not even the license row)
    assert command._apply_attribution(symbol, CC0_ATM, dry_run=True) == [
        "license",
        "author",
        "author_url",
        "source_url",
        "source_ident",
    ]
    assert not License.objects.filter(slug="cc-zero-1.0").exists()
    symbol.refresh_from_db()
    assert symbol.license == license_

    assert command._apply_attribution(symbol, CC0_ATM, dry_run=False) == [
        "license",
        "author",
        "author_url",
        "source_url",
        "source_ident",
    ]
    symbol.refresh_from_db()
    assert symbol.license.slug == "cc-zero-1.0"
    assert symbol.license.attribution_required is False  # a public-domain dedication
    assert symbol.author == "Temaki contributors"
    assert symbol.source_ident == "temaki:atm"
    # idempotent: nothing left to change
    assert command._apply_attribution(symbol, CC0_ATM, dry_run=False) == []


# --- superseded files stay in storage -----------------------------------------


def test_superseded_files_are_kept_for_the_gc(
    license_: License, tmp_path: Path
) -> None:
    """Cached hut responses and the SVG redirects reference the old file
    name for up to a week — a replacement never deletes it, it is reported
    for the GC pass instead."""
    command = _command()
    first = tmp_path / "atm.svg"
    first.write_text(ATM_SVG)
    symbol, _ = command._get_or_create_symbol(
        first, "mono", "atm", license_, dry_run=False
    )
    assert symbol is not None
    old = symbol.svg_file.name
    assert old is not None

    second = tmp_path / "atm.svg"
    second.write_text(OTHER_SVG)
    command._get_or_create_symbol(second, "mono", "atm", license_, dry_run=False)

    symbol.refresh_from_db()
    assert symbol.svg_file.name != old
    assert default_storage.exists(old)
    assert command._superseded == [old]
    assert _stored_bytes("atm", "mono") == sanitize_svg(OTHER_SVG.encode())


def test_dangling_stored_file_is_healed(license_: License, tmp_path: Path) -> None:
    symbol, _ = _command()._get_or_create_symbol(
        _dirty_svg(tmp_path), "mono", "atm", license_, dry_run=False
    )
    assert symbol is not None
    gone = symbol.svg_file.name
    assert gone is not None
    default_storage.delete(gone)

    asset = tmp_path / "atm.svg"
    asset.write_text(ATM_SVG)
    _command()._get_or_create_symbol(asset, "mono", "atm", license_, dry_run=False)
    symbol.refresh_from_db()
    restored = symbol.svg_file.name
    assert restored is not None
    assert default_storage.exists(restored)
    assert symbol.svg_file.read() == sanitize_svg(ATM_SVG.encode())


# --- the command as a whole ----------------------------------------------------


def test_handle_uploads_owned_glyphs_with_their_credit_and_color(
    license_: License, tmp_path: Path
) -> None:
    assets = tmp_path / "assets"
    _write(assets / "zz-credited/mono/zz-credited.svg", GROUP_SVG)
    _write(assets / "zz-credited/mono/zz-atm.svg", ATM_SVG)
    _write(assets / "zz-legacy/mono/zz-hut.svg", OTHER_SVG)
    write_credits(
        assets,
        "zz-credited",
        _credits(
            {
                "zz-credited": _entry(CC0_ATM, "#115e59"),
                "zz-atm": _entry(CC0_ATM, "#166534"),
            }
        ),
    )
    # production-like state: the kind row exists with placeholder bytes and
    # the legacy stamp, and the kind already links it
    stale, _ = _command()._get_or_create_symbol(
        _dirty_svg(tmp_path), "mono", "zz-atm", license_, dry_run=False
    )
    assert stale is not None
    credited = Category.objects.create(slug="zz-credited")
    Category.objects.create(slug="zz-atm", parent=credited, symbol_mono=stale)
    legacy = Category.objects.create(slug="zz-legacy")
    Category.objects.create(slug="zz-hut", parent=legacy)

    out = _run(assets)

    atm = Symbol.objects.get(slug="zz-atm", style="mono")
    assert _stored_bytes("zz-atm", "mono") == sanitize_svg(ATM_SVG.encode())
    assert atm.license.slug == "cc-zero-1.0" and atm.author == "Temaki contributors"
    group = Symbol.objects.get(slug="zz-credited", style="mono")
    assert group.svg_file.read() == sanitize_svg(GROUP_SVG.encode())
    assert group.license.slug == "cc-zero-1.0"
    hut = Symbol.objects.get(slug="zz-hut", style="mono")
    assert hut.license.slug == "flaticon_premium"  # no credits → legacy stamp
    credited.refresh_from_db()
    assert credited.symbol_mono == group and credited.color == "#115e59"
    kind = Category.objects.get(slug="zz-atm")
    assert kind.symbol_mono == atm and kind.color == "#166534"
    for label, n in (
        ("Symbols created", 2),
        ("Glyphs updated", 1),
        ("Symbols re-attributed", 1),
        ("Colors set", 2),
    ):
        assert _count(out, label, n), (label, out)

    # a second run changes nothing
    again = _run(assets)
    for label in (
        "Symbols created",
        "Glyphs updated",
        "Symbols re-attributed",
        "Colors set",
    ):
        assert _count(again, label, 0), (label, again)


def test_handle_never_writes_or_credits_a_fallback(
    license_: License, tmp_path: Path
) -> None:
    assets = tmp_path / "assets"
    _write(assets / "zz-auto/mono/zz-auto.svg", GROUP_SVG)  # the group's own glyph
    write_credits(assets, "zz-auto", _credits({"zz-auto": _entry(CC0_ATM, "#334155")}))
    # a row another pack made (think transport's ``parking``), linked from a
    # kind that has no file of its own in this group
    foreign, _ = _command()._get_or_create_symbol(
        _dirty_svg(tmp_path), "mono", "zz-park", license_, dry_run=False
    )
    assert foreign is not None
    name = foreign.svg_file.name
    auto = Category.objects.create(slug="zz-auto")
    Category.objects.create(slug="zz-park", parent=auto, symbol_mono=foreign)

    out = _run(assets)

    foreign.refresh_from_db()
    assert foreign.svg_file.name == name and foreign.license == license_  # untouched
    assert Category.objects.get(slug="zz-park").symbol_mono == foreign  # still linked
    assert "Updated glyph: zz-park" not in out
    assert (
        Category.objects.get(slug="zz-park").color == "#4B8E43"
    )  # not this pack's kind
    auto.refresh_from_db()
    assert auto.symbol_mono is not None
    assert auto.symbol_mono.slug == "zz-auto" and auto.color == "#334155"
    assert auto.symbol_mono.svg_file.read() == sanitize_svg(GROUP_SVG.encode())


def test_handle_credits_a_fallback_row_from_its_group_glyph(
    db: None, tmp_path: Path
) -> None:
    """A kind without a file of its own gets a new row from the group glyph
    — with that glyph's credit (it holds those bytes), not the legacy stamp."""
    _ = db  # pytest-django DB gate
    assets = tmp_path / "assets"
    _write(assets / "zz-g/mono/zz-g.svg", GROUP_SVG)
    write_credits(assets, "zz-g", _credits({"zz-g": _entry(CC0_ATM, "#115e59")}))
    group = Category.objects.create(slug="zz-g")
    Category.objects.create(slug="zz-plain", parent=group)

    out = _run(assets)

    row = Symbol.objects.get(slug="zz-plain", style="mono")
    assert row.svg_file.read() == sanitize_svg(GROUP_SVG.encode())
    assert row.license.slug == "cc-zero-1.0" and row.author == "Temaki contributors"
    group.refresh_from_db()
    assert group.color == "#115e59"
    # the kind does not take the group's color: the credit belongs to the glyph
    assert Category.objects.get(slug="zz-plain").color == "#4B8E43"
    assert _count(out, "Symbols created", 2)


def test_handle_resolves_contract_group_nodes_in_the_map_tree(
    db: None, tmp_path: Path
) -> None:
    """``map > amenity > group``: the group node's glyph lives in
    ``<group>/<style>/<group>.svg``, which a parent-based lookup never finds;
    the super-root above it is no group node and keeps its color."""
    _ = db  # pytest-django DB gate
    assets = tmp_path / "assets"
    _write(assets / "zz-group/mono/zz-group.svg", GROUP_SVG)
    _write(assets / "zz-group/mono/zz-kind.svg", ATM_SVG)
    write_credits(
        assets, "zz-group", _credits({"zz-group": _entry(CC0_ATM, "#115e59")})
    )
    amenity = Category.objects.get(slug="amenity", parent__slug="map")
    amenity_before = amenity.color
    group = Category.objects.create(slug="zz-group", parent=amenity)
    Category.objects.create(slug="zz-kind", parent=group)

    _run(assets)

    assert Symbol.objects.get(slug="zz-group", style="mono").svg_file.read() == (
        sanitize_svg(GROUP_SVG.encode())
    )
    group.refresh_from_db()
    assert group.symbol_mono is not None
    assert group.symbol_mono.slug == "zz-group" and group.color == "#115e59"
    kind = Category.objects.get(slug="zz-kind")
    assert kind.symbol_mono is not None and kind.symbol_mono.slug == "zz-kind"
    amenity.refresh_from_db()
    assert amenity.color == amenity_before


def test_map_super_roots_are_no_group_nodes(license_: License, tmp_path: Path) -> None:
    """``map > transport`` (the super-root) shares its slug with the
    ``transport`` group node: only the node is that group's — the super-root
    shares the glyph (same row) but is not recolored."""
    assets = tmp_path / "assets"
    _write(assets / "transport/mono/transport.svg", GROUP_SVG)
    write_credits(
        assets, "transport", _credits({"transport": _entry(CC0_ATM, "#115e59")})
    )
    root = Category.objects.create(slug="zz-map")
    super_root = Category.objects.create(slug="transport", parent=root, color="#123456")
    node = Category.objects.create(slug="transport", parent=super_root)
    # the row as the migrations left it, linked from the super-root
    placeholder, _ = _command()._get_or_create_symbol(
        _dirty_svg(tmp_path), "mono", "transport", license_, dry_run=False
    )
    assert placeholder is not None
    super_root.symbol_mono = placeholder
    super_root.save()

    _run(assets)

    row = Symbol.objects.get(slug="transport", style="mono")
    assert row.svg_file.read() == sanitize_svg(GROUP_SVG.encode())
    node.refresh_from_db()
    assert node.symbol_mono == row and node.color == "#115e59"
    super_root.refresh_from_db()
    assert super_root.symbol_mono == row and super_root.color == "#123456"


def test_handle_looks_up_kind_files_by_category_slug(db: None, tmp_path: Path) -> None:
    """``availability/mono/low.svg`` is the file of the kind ``low``; its
    *row* key carries the parent prefix (``availability_low``)."""
    _ = db  # pytest-django DB gate
    assets = tmp_path / "assets"
    _write(assets / "zz-avail/mono/low.svg", ATM_SVG)
    _write(assets / "zz-avail/mono/unknown.svg", OTHER_SVG)
    group = Category.objects.create(slug="zz-avail")
    Category.objects.create(slug="low", parent=group)
    Category.objects.create(slug="unknown", parent=group)

    _run(assets)

    assert Symbol.objects.get(slug="zz-avail_low", style="mono").svg_file.read() == (
        sanitize_svg(ATM_SVG.encode())
    )
    assert Symbol.objects.get(
        slug="zz-avail_unknown", style="mono"
    ).svg_file.read() == sanitize_svg(OTHER_SVG.encode())
    low = Category.objects.get(slug="low", parent=group)
    assert low.symbol_mono is not None and low.symbol_mono.slug == "zz-avail_low"


def test_handle_owns_the_overlay_vocabulary_from_its_pack(
    db: None, tmp_path: Path
) -> None:
    """The route/area overlays' categories live under a vocabulary root
    (``overlays``, not under ``map``): their kind files in the overlays
    pack own the rows and the pack's colors reach them; the root itself
    ships no glyph."""
    _ = db  # pytest-django DB gate
    assets = tmp_path / "assets"
    _write(assets / "zz-overlays/mono/zz-track.svg", ATM_SVG)
    write_credits(
        assets, "zz-overlays", _credits({"zz-track": _entry(CC0_ATM, "#1d4ed8")})
    )
    root = Category.objects.create(slug="zz-overlays")
    Category.objects.create(slug="zz-track", parent=root)

    out = _run(assets)

    row = Symbol.objects.get(slug="zz-track", style="mono")
    assert row.svg_file.read() == sanitize_svg(ATM_SVG.encode())
    assert row.license.slug == "cc-zero-1.0"
    kind = Category.objects.get(slug="zz-track", parent=root)
    assert kind.symbol_mono == row and kind.color == "#1d4ed8"
    root.refresh_from_db()
    assert root.symbol_mono is None
    assert _count(out, "Symbols created", 1)


def test_handle_fails_loud_when_two_packs_ship_different_glyphs_for_one_row(
    db: None, tmp_path: Path
) -> None:
    """Which pack wins is an owner decision, not a precedence rule."""
    _ = db  # pytest-django DB gate
    assets = tmp_path / "assets"
    _write(assets / "zz-a/mono/zz-shared.svg", ATM_SVG)
    _write(assets / "zz-b/mono/zz-shared.svg", OTHER_SVG)
    a = Category.objects.create(slug="zz-a")
    b = Category.objects.create(slug="zz-b")
    Category.objects.create(slug="zz-shared", parent=a)
    Category.objects.create(slug="zz-shared", parent=b)

    with pytest.raises(CommandError, match="one pack must own it") as excinfo:
        _run(assets)

    message = str(excinfo.value)
    assert "zz-a/mono/zz-shared.svg" in message and "zz-b/mono/zz-shared.svg" in message
    assert "zz-a.zz-shared" in message and "zz-b.zz-shared" in message
    assert not Symbol.objects.filter(slug="zz-shared").exists()  # nothing written


def test_handle_accepts_identical_glyphs_from_two_packs(
    db: None, tmp_path: Path
) -> None:
    """``bakery`` from ``groceries`` and ``food_supply``: one row, both link."""
    _ = db  # pytest-django DB gate
    assets = tmp_path / "assets"
    _write(assets / "zz-a/mono/zz-shared.svg", ATM_SVG)
    _write(assets / "zz-b/mono/zz-shared.svg", ATM_SVG)
    a = Category.objects.create(slug="zz-a")
    b = Category.objects.create(slug="zz-b")
    Category.objects.create(slug="zz-shared", parent=a)
    Category.objects.create(slug="zz-shared", parent=b)

    _run(assets)

    assert Symbol.objects.filter(slug="zz-shared", style="mono").count() == 1
    row = Symbol.objects.get(slug="zz-shared", style="mono")
    for parent in (a, b):
        assert Category.objects.get(slug="zz-shared", parent=parent).symbol_mono == row


def test_a_group_namesake_links_the_row_the_house_pack_owns(
    license_: License, tmp_path: Path
) -> None:
    """``restaurant.restaurant`` ships no glyph of its own (the house packs
    win): its node and its same-named kind link the row the house kind file
    owns — which follows *that* file: bytes, and the legacy stamp once the
    credit of the pack that used to own it is gone."""
    assets = tmp_path / "assets"
    _write(assets / "zz-house/mono/zz-resto.svg", OTHER_SVG)  # the house kind file
    house = Category.objects.create(slug="zz-house")
    Category.objects.create(slug="zz-resto", parent=house)
    namesake = Category.objects.create(slug="zz-resto", color="#123456")
    Category.objects.create(slug="zz-resto", parent=namesake, color="#654321")
    # the row as the old pack left it: its glyph, its credit
    stale, _ = _command()._get_or_create_symbol(
        _dirty_svg(tmp_path),
        "mono",
        "zz-resto",
        license_,
        dry_run=False,
        credit=_entry(CC0_ATM),
    )
    assert stale is not None

    out = _run(assets)

    stale.refresh_from_db()
    assert stale.svg_file.read() == sanitize_svg(OTHER_SVG.encode())
    assert stale.license.slug == "flaticon_premium"  # the house pack has no credit
    assert not stale.author and not stale.source_ident  # the old credit is gone
    namesake.refresh_from_db()
    for category in (
        namesake,
        Category.objects.get(slug="zz-resto", parent=namesake),
        Category.objects.get(slug="zz-resto", parent=house),
    ):
        assert category.symbol_mono == stale
    namesake.refresh_from_db()
    assert namesake.color == "#123456"  # the house color is not the namesake's
    assert _count(out, "Glyphs updated", 1)
    assert _count(out, "Symbols re-attributed", 1)


def test_handle_fails_loud_on_a_malformed_credits_file(
    db: None, tmp_path: Path
) -> None:
    _ = db  # pytest-django DB gate
    assets = tmp_path / "assets"
    _write(assets / "zz-bad/mono/zz-bad.svg", GROUP_SVG)
    _write(assets / "zz-bad/credits.json", "{not json")
    Category.objects.create(slug="zz-bad")

    with pytest.raises(CommandError, match="unreadable credits file"):
        _run(assets)
    assert not Symbol.objects.filter(slug="zz-bad").exists()  # nothing restamped
