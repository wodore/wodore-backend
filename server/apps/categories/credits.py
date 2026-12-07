"""License, credit and color of category icons: iconpack → assets → ``Symbol``.

The iconpacks (``iconpacks/<group>/pack.json``, iconpilot schema v2) carry a
pack-level ``license`` default and per-icon overrides — adopted glyphs name
their source, author and (when it differs) their own license — plus a
``main_color`` per icon. Consuming code must be able to credit the artwork
without ``iconpacks/`` being present (it is not shipped in containers), so
:command:`category_pack_to_assets` resolves the license per icon and writes
``assets/<group>/credits.json`` next to the SVGs it regenerates: one entry
per icon holding its license and its category color.
:command:`category_sync_assets` applies them to the rows a pack *owns* (see
there). Groups without license information (the Flaticon-era assets, the
accommodation pack) carry no credits file: their symbols keep the legacy
``flaticon_premium`` stamp and their colors stay whatever their migrations
set.

The merge rule mirrors ``iconpilot.pack.resolve_license``: an icon entry
overrides the pack default field by field; an entry under *another* license
is other artwork and inherits nothing from the pack default.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

#: Per-group attribution file written next to the regenerated assets.
CREDITS_FILENAME = "credits.json"
CREDITS_SCHEMA = 1

#: Stamp the sync command used for everything before credits existed.
LEGACY_LICENSE_SLUG = "flaticon_premium"

#: Fields of a pack/icon ``license`` entry (iconpilot ``$defs/licenseFields``).
LICENSE_FIELDS: tuple[str, ...] = (
    "spdx",
    "name",
    "url",
    "author",
    "author_url",
    "source",
    "source_ref",
    "source_ident",
)

#: SPDX ids that need no credit at all.
PUBLIC_DOMAIN_SPDX: frozenset[str] = frozenset(
    {"CC0-1.0", "CC-PDDC", "PDDL-1.0", "OPL-1.0", "WTFPL"}
)

#: ``Symbol`` field lengths — credit values are cut to fit.
_FIELD_MAX: dict[str, int] = {
    "author": 255,
    "author_url": 500,
    "source_url": 500,
    "source_ident": 512,
}

#: a group directory name — one path segment, never a traversal
_GROUP_SLUG = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")


def resolve_license(
    pack: dict[str, Any], icon: dict[str, Any] | None
) -> dict[str, str]:
    """The license that applies to a pack or one of its icons (may be empty).

    An icon entry overrides the pack default field by field; an entry under
    another license is other artwork and inherits nothing from the default
    (its credit least of all).
    """
    base = pack.get("license") or {}
    own = (icon or {}).get("license") or {}
    if own.get("spdx") and own["spdx"] != base.get("spdx"):
        merged: dict[str, str] = dict(own)
    else:
        merged = {**base, **own}
    return {key: value for key, value in merged.items() if key in LICENSE_FIELDS}


def license_title(license: dict[str, str]) -> str:
    """Human title of a license entry (falls back to the SPDX id)."""
    return license.get("name") or license["spdx"]


def license_url(license: dict[str, str]) -> str:
    """URL of the license text: the entry's own, else the spdx.org page."""
    return license.get("url") or f"https://spdx.org/licenses/{license['spdx']}.html"


def attribution_required(license: dict[str, str]) -> bool:
    """Whether the license asks for credit/notice (everything but public
    domain dedications — permissive licenses still want their notice kept)."""
    return license["spdx"] not in PUBLIC_DOMAIN_SPDX


def _short_title(spdx: str) -> str:
    """``License.name`` is 40 chars: a short form of the SPDX id."""
    if spdx.startswith("LicenseRef-"):
        return spdx[len("LicenseRef-") :]
    return spdx.replace("-", " ")


def build_credits(pack_id: str, pack: dict[str, Any]) -> dict[str, Any] | None:
    """The credits file content for a pack, or ``None`` without any license.

    Every icon with a resolved license gets its license and — when the pack
    names one — its ``main_color`` (production rows created after the color
    migration get their color from here).
    """
    pack_license = resolve_license(pack, None)
    icons: dict[str, dict[str, Any]] = {}
    for icon_id, icon in pack.get("icons", {}).items():
        resolved = resolve_license(pack, icon)
        if not resolved.get("spdx"):
            continue
        entry: dict[str, Any] = {"license": resolved}
        if icon.get("main_color"):
            entry["color"] = icon["main_color"]
        icons[icon_id] = entry
    if not pack_license and not icons:
        return None
    credits: dict[str, Any] = {
        "schema": CREDITS_SCHEMA,
        "pack": pack_id,
        "icons": icons,
    }
    if pack_license:
        credits["license"] = pack_license
    return credits


def _group_dir(assets_root: Path, group: str) -> Path:
    """``<assets_root>/<group>`` for a plain group slug (one path segment)."""
    if not _GROUP_SLUG.match(group):
        msg = f"invalid asset group {group!r}"
        raise ValueError(msg)
    return assets_root / group


def write_credits(
    assets_root: Path, pack_id: str, credits: dict[str, Any] | None
) -> Path | None:
    """Write (or, with ``None``, remove a stale) ``<assets_root>/<pack>/credits.json``."""
    path = _group_dir(assets_root, pack_id) / CREDITS_FILENAME
    if credits is None:
        path.unlink(missing_ok=True)
        return None
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(credits, indent=2, ensure_ascii=False) + "\n")
    return path


def read_credits(assets_root: Path, group: str) -> dict[str, Any]:
    """Credits of one asset group; ``{}`` only when there is no file.

    A file that exists but cannot be parsed is an error: silently treating
    it as "no credits" would restamp a pack's symbols with the legacy
    license on the next run.
    """
    path = _group_dir(assets_root, group) / CREDITS_FILENAME
    try:
        credits = json.loads(path.read_text())
    except FileNotFoundError:
        return {}
    except (OSError, json.JSONDecodeError) as exc:
        msg = f"unreadable credits file {path}: {exc}"
        raise ValueError(msg) from exc
    if isinstance(credits, dict):
        return credits
    msg = f"credits file {path} must contain an object"
    raise ValueError(msg)


def license_of(entry: dict[str, Any] | None) -> dict[str, str] | None:
    """The license (a dict carrying ``spdx``) of a credits entry."""
    license = (entry or {}).get("license")
    if isinstance(license, dict) and license.get("spdx"):
        return license
    return None


def color_of(entry: dict[str, Any] | None) -> str | None:
    """The category color a credits entry carries, if any."""
    color = (entry or {}).get("color")
    return color if isinstance(color, str) and color else None


def credit_for(credits: dict[str, Any], slug: str) -> dict[str, Any] | None:
    """Credits entry of one icon (``slug`` = asset file stem), if licensed."""
    entry = (credits.get("icons") or {}).get(slug)
    return entry if isinstance(entry, dict) and license_of(entry) else None


def license_row_fields(license: dict[str, str]) -> dict[str, Any]:
    """``License`` defaults for a license entry (get-or-create by slug)."""
    spdx = license["spdx"]
    who = license.get("author") or ""
    where = license.get("source") or ""
    description = " · ".join(part for part in (who, where) if part)
    spdx_upper = spdx.upper()
    return {
        "name": _short_title(spdx)[:40],
        "fullname": license_title(license)[:100],
        "url": license_url(license)[:300],
        "description": description,
        "is_active": True,
        "attribution_required": attribution_required(license),
        "no_commercial": "-NC" in spdx_upper,
        "no_modifying": "-ND" in spdx_upper,
        "share_alike": "-SA" in spdx_upper,
        "no_publication": False,
    }


def symbol_attribution(entry: dict[str, Any] | None) -> dict[str, str]:
    """The ``Symbol`` credit fields a credits entry carries (cut to fit).

    The license entry names the upstream file ``source``; the symbol field
    is ``source_url``.
    """
    license = license_of(entry) or {}
    return {
        "author": (license.get("author") or "")[: _FIELD_MAX["author"]],
        "author_url": (license.get("author_url") or "")[: _FIELD_MAX["author_url"]],
        "source_url": (license.get("source") or "")[: _FIELD_MAX["source_url"]],
        "source_ident": (license.get("source_ident") or "")[
            : _FIELD_MAX["source_ident"]
        ],
    }
