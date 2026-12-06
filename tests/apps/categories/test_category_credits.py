"""Iconpack licenses and colors → ``credits.json``.

``category_pack_to_assets`` resolves the pack license per icon and writes
``<group>/credits.json`` next to the assets it regenerates; the sync reads
it for the rows a pack owns. These tests pin the pure helpers and the
pack → assets hop.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

import pytest

from django.core.management import call_command
from django.core.management.base import CommandError

from server.apps.categories.credits import (
    build_credits,
    color_of,
    credit_for,
    license_of,
    license_row_fields,
    read_credits,
    resolve_license,
    symbol_attribution,
    write_credits,
)
from server.apps.categories.management.commands import category_pack_to_assets
from server.apps.categories.management.commands.category_sync_assets import (
    Command as SyncAssetsCommand,
)

CC0 = {
    "spdx": "CC0-1.0",
    "name": "CC0 1.0 Universal",
    "url": "https://creativecommons.org/publicdomain/zero/1.0/",
}
CC_BY = {
    "spdx": "CC-BY-4.0",
    "name": "Creative Commons Attribution 4.0 International",
    "url": "https://creativecommons.org/licenses/by/4.0/",
    "author": "Fonticons, Inc. (Font Awesome Free)",
    "author_url": "https://fontawesome.com",
    "source": "https://github.com/FortAwesome/Font-Awesome/blob/6.7.2/svgs/solid/plug.svg",
    "source_ref": "6.7.2",
    "source_ident": "fas-solid:plug",
}
TEMAKI_CREDIT = {
    "author": "Temaki contributors",
    "author_url": "https://github.com/rapideditor/temaki",
    "source": "https://github.com/rapideditor/temaki/blob/f2bb538/icons/atm.svg",
    "source_ref": "f2bb538",
    "source_ident": "temaki:atm",
}


def _pack() -> dict[str, Any]:
    return {
        "schema": 2,
        "name": "finance",
        "version": "0.1.0",
        "spec": {"viewBox": "0 0 24 24", "allowed_elements": ["path"]},
        "license": dict(CC0),
        "icons": {
            "atm": {
                "brief": "ATM",
                "main_color": "#b91c1c",
                "license": dict(TEMAKI_CREDIT),
                "variants": {},
            },
            "plug": {
                "brief": "plug",
                "main_color": "#4338ca",
                "license": dict(CC_BY),
                "variants": {},
            },
            "plain": {"brief": "inherits the pack default", "variants": {}},
        },
    }


# --- resolution (mirrors iconpilot.pack.resolve_license) ----------------------


def test_resolve_license_merges_credit_over_the_pack_default() -> None:
    pack = _pack()
    assert resolve_license(pack, pack["icons"]["atm"]) == {**CC0, **TEMAKI_CREDIT}
    assert resolve_license(pack, pack["icons"]["plain"]) == CC0
    assert resolve_license({"icons": {}}, None) == {}


def test_another_license_is_other_artwork_and_inherits_nothing() -> None:
    pack = _pack()
    # CC BY: the pack's CC0 title/link *and* credit do not carry over
    assert resolve_license(pack, pack["icons"]["plug"]) == CC_BY
    pack["icons"]["plug"]["license"] = {"spdx": "CC-BY-4.0"}
    assert resolve_license(pack, pack["icons"]["plug"]) == {"spdx": "CC-BY-4.0"}
    # a credit-only override needs no spdx of its own
    pack["license"] = dict(CC_BY)
    pack["icons"]["plug"]["license"] = {"source_ident": "fas-solid:plug"}
    assert resolve_license(pack, pack["icons"]["plug"]) == {
        **CC_BY,
        "source_ident": "fas-solid:plug",
    }


def test_build_credits_lists_license_and_color_of_every_licensed_icon() -> None:
    credits = build_credits("finance", _pack())
    assert credits is not None
    assert credits["schema"] == 1 and credits["pack"] == "finance"
    assert credits["license"] == CC0
    assert set(credits["icons"]) == {"atm", "plug", "plain"}
    assert credits["icons"]["plug"] == {"license": CC_BY, "color": "#4338ca"}
    assert credits["icons"]["atm"]["license"]["source_ident"] == "temaki:atm"
    assert credits["icons"]["atm"]["color"] == "#b91c1c"
    assert credits["icons"]["plain"] == {"license": CC0}  # no main_color, no color


def test_build_credits_none_without_any_license() -> None:
    pack = _pack()
    del pack["license"]
    for icon in pack["icons"].values():
        icon.pop("license", None)
    assert build_credits("finance", pack) is None


def test_credits_file_roundtrip_and_stale_removal(tmp_path: Path) -> None:
    assert (
        write_credits(tmp_path, "finance", build_credits("finance", _pack()))
        is not None
    )
    credits = read_credits(tmp_path, "finance")
    assert credit_for(credits, "atm") == {
        "license": {**CC0, **TEMAKI_CREDIT},
        "color": "#b91c1c",
    }
    assert license_of(credit_for(credits, "atm")) == {**CC0, **TEMAKI_CREDIT}
    assert color_of(credit_for(credits, "atm")) == "#b91c1c"
    assert color_of(credit_for(credits, "plain")) is None
    assert credit_for(credits, "nope") is None
    assert license_of(None) is None and color_of(None) is None
    # a pack that lost its license information clears the stale file
    assert write_credits(tmp_path, "finance", None) is None
    assert not (tmp_path / "finance" / "credits.json").exists()
    assert read_credits(tmp_path, "finance") == {}


def test_unreadable_credits_fail_loud(tmp_path: Path) -> None:
    """Only a *missing* file means "no credits" — a broken one must never
    silently restamp a pack's symbols with the legacy license."""
    (tmp_path / "broken").mkdir()
    (tmp_path / "broken" / "credits.json").write_text("{not json")
    with pytest.raises(ValueError, match="unreadable credits file"):
        read_credits(tmp_path, "broken")
    (tmp_path / "broken" / "credits.json").write_text("[]")
    with pytest.raises(ValueError, match="must contain an object"):
        read_credits(tmp_path, "broken")


def test_credits_paths_reject_non_slugs(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="invalid asset group"):
        write_credits(tmp_path, "../evil", None)
    with pytest.raises(ValueError, match="invalid asset group"):
        read_credits(tmp_path, "a/b")


def test_license_and_symbol_fields_from_a_license() -> None:
    row = license_row_fields(CC_BY)
    assert row["name"] == "CC BY 4.0"  # fits License.name (40)
    assert row["fullname"] == CC_BY["name"]
    assert row["url"] == CC_BY["url"]
    assert row["attribution_required"] is True
    assert not row["no_commercial"] and not row["no_modifying"]
    assert not row["share_alike"] and not row["no_publication"]
    assert "Fonticons" in row["description"]

    public = license_row_fields({**CC0, **TEMAKI_CREDIT})
    assert public["attribution_required"] is False
    assert public["name"] == "CC0 1.0"
    assert public["url"] == CC0["url"]
    # the spdx.org page stands in when the entry names no url
    assert (
        license_row_fields({"spdx": "MIT"})["url"]
        == "https://spdx.org/licenses/MIT.html"
    )
    assert (
        license_row_fields({"spdx": "LicenseRef-Wodore-Owned"})["name"]
        == "Wodore-Owned"
    )
    # the Creative Commons restrictions follow the id
    assert license_row_fields({"spdx": "CC-BY-SA-4.0"})["share_alike"] is True
    assert license_row_fields({"spdx": "CC-BY-NC-4.0"})["no_commercial"] is True
    assert license_row_fields({"spdx": "CC-BY-ND-4.0"})["no_modifying"] is True

    assert symbol_attribution({"license": {**CC0, **TEMAKI_CREDIT}}) == {
        "author": "Temaki contributors",
        "author_url": "https://github.com/rapideditor/temaki",
        "source_url": TEMAKI_CREDIT["source"],
        "source_ident": "temaki:atm",
    }
    assert symbol_attribution({"license": CC0}) == {
        "author": "",
        "author_url": "",
        "source_url": "",
        "source_ident": "",
    }
    # values are cut to the Symbol field lengths
    long = {
        "license": {
            "spdx": "MIT",
            "author": "x" * 300,
            "author_url": "https://e.example/" + "y" * 600,
            "source": "https://e.example/" + "z" * 600,
            "source_ident": "q" * 600,
        }
    }
    cut = symbol_attribution(long)
    assert [len(v) for v in cut.values()] == [255, 500, 500, 512]


# --- category_pack_to_assets writes the credits next to the assets ------------


SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24"><path d="M0 0"/></svg>'
)


def _checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pack: dict[str, Any]
) -> Path:
    """A minimal repo layout under tmp_path; svgo is replaced by a copy."""
    monkeypatch.chdir(tmp_path)
    pack_dir = tmp_path / "iconpacks" / pack["name"]
    for icon_id in pack["icons"]:
        (pack_dir / "icons" / icon_id).mkdir(parents=True)
        for variant in ("mono", "color", "primitive"):
            (pack_dir / "icons" / icon_id / f"{variant}.svg").write_text(SVG)
            pack["icons"][icon_id].setdefault("variants", {})[variant] = {
                "style": "mono-filled",
                "status": "approved",
            }
    (pack_dir / "pack.json").write_text(json.dumps(pack))
    (tmp_path / "server" / "apps" / "categories" / "assets").mkdir(parents=True)

    def fake_optimize(_command: str, src: str, *args: str) -> None:
        # the real call is call_command("category_optimize_svgs", stage, "-o", out)
        out = args[args.index("-o") + 1]
        shutil.copytree(src, out, dirs_exist_ok=True)

    monkeypatch.setattr(category_pack_to_assets, "call_command", fake_optimize)
    return pack_dir


def test_pack_to_assets_writes_resolved_credits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _checkout(tmp_path, monkeypatch, _pack())
    call_command("category_pack_to_assets", "--pack", "finance")

    assets = tmp_path / "server" / "apps" / "categories" / "assets" / "finance"
    # svgo emits no final newline, the repo's end-of-file hook demands one
    assert (assets / "mono" / "atm.svg").read_bytes() == f"{SVG}\n".encode()
    credits = json.loads((assets / "credits.json").read_text())
    assert credits["license"] == CC0
    assert credits["icons"]["plug"] == {"license": CC_BY, "color": "#4338ca"}
    assert credits["icons"]["atm"] == {
        "license": {**CC0, **TEMAKI_CREDIT},
        "color": "#b91c1c",
    }
    assert credits["icons"]["plain"] == {"license": CC0}


def test_pack_to_assets_clears_stale_credits_for_unlicensed_packs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pack = _pack()
    del pack["license"]
    for icon in pack["icons"].values():
        icon.pop("license", None)
    _checkout(tmp_path, monkeypatch, pack)
    assets = tmp_path / "server" / "apps" / "categories" / "assets" / "finance"
    assets.mkdir(parents=True)
    (assets / "credits.json").write_text('{"stale": true}')

    call_command("category_pack_to_assets", "--pack", "finance")

    assert (assets / "mono" / "atm.svg").is_file()
    assert not (assets / "credits.json").exists()


def test_pack_to_assets_fails_loud_when_svgo_drops_a_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A half-regenerated group must not reach the sync: neither its assets
    nor its credits change when svgo produces no output for one file."""
    _checkout(tmp_path, monkeypatch, _pack())
    assets = tmp_path / "server" / "apps" / "categories" / "assets" / "finance"
    (assets / "mono").mkdir(parents=True)
    (assets / "mono" / "atm.svg").write_text("previous")
    (assets / "credits.json").write_text('{"previous": true}')

    def dropping_optimize(_command: str, src: str, *args: str) -> None:
        out = Path(args[args.index("-o") + 1])
        shutil.copytree(src, out, dirs_exist_ok=True)
        (out / "finance" / "mono" / "atm.svg").unlink()

    monkeypatch.setattr(category_pack_to_assets, "call_command", dropping_optimize)

    with pytest.raises(CommandError, match="svgo produced no output for atm.svg"):
        call_command("category_pack_to_assets", "--pack", "finance")

    assert (assets / "mono" / "atm.svg").read_text() == "previous"
    assert json.loads((assets / "credits.json").read_text()) == {"previous": True}
    assert not (assets / "color").exists()  # nothing was copied at all


def test_pack_to_assets_dry_run_announces_credits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _checkout(tmp_path, monkeypatch, _pack())
    call_command("category_pack_to_assets", "--pack", "finance", "--dry-run")
    out = capsys.readouterr().out
    # paths are printed relative to the checkout the command runs in
    assert "+ server/apps/categories/assets/finance/credits.json" in out
    assert not (
        tmp_path / "server" / "apps" / "categories" / "assets" / "finance"
    ).exists()


def test_sync_default_assets_dir_points_into_the_repo() -> None:
    assert SyncAssetsCommand.default_assets.parts[-3:] == (
        "apps",
        "categories",
        "assets",
    )
    assert SyncAssetsCommand.default_assets.is_dir()
