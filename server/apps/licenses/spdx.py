"""SPDX identifiers → slugs of the curated license registry.

The registry (``server/apps/licenses/fixtures/licenses.yaml``, loaded by
``app licenses``) predates SPDX-style slugs: CC0 1.0 is ``cc-zero-1.0``,
CC BY 4.0 is ``cc-by-4.0``, an "all rights reserved" work is ``copyright``.
Anything that carries an SPDX id (iconpack licenses, imports) resolves to
the curated row through :func:`license_slug` instead of minting a
near-duplicate ``cc0-1.0``.
"""

from __future__ import annotations

#: SPDX ids whose registry slug differs from the lower-cased id (everything
#: else — ``CC-BY-4.0``, ``MIT``, ``Apache-2.0``, … — already matches it).
SPDX_TO_REGISTRY_SLUG: dict[str, str] = {
    "CC0-1.0": "cc-zero-1.0",
    # wodore's own artwork: the registry's "Alle Rechte vorbehalten" row
    "LicenseRef-Wodore-Owned": "copyright",
}


def license_slug(spdx: str) -> str:
    """Registry slug for an SPDX id — the curated row's slug when the
    registry has one, else the lower-cased id (``CC-BY-4.0`` → ``cc-by-4.0``,
    which is how the importer-produced slugs already look)."""
    return SPDX_TO_REGISTRY_SLUG.get(spdx, spdx.lower())
