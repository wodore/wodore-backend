"""SPDX ids resolve to the curated license registry's slugs."""

from __future__ import annotations

import pytest

from server.apps.licenses.spdx import SPDX_TO_REGISTRY_SLUG, license_slug


@pytest.mark.parametrize(
    ("spdx", "slug"),
    [
        ("CC0-1.0", "cc-zero-1.0"),
        ("CC-BY-4.0", "cc-by-4.0"),
        ("MIT", "mit"),
        ("Apache-2.0", "apache-2.0"),
        ("LicenseRef-Wodore-Owned", "copyright"),
        # unknown ids fall back to the lower-cased id — the shape the
        # importer-produced slugs already have
        ("CC-BY-2.5", "cc-by-2.5"),
        ("LicenseRef-Other", "licenseref-other"),
    ],
)
def test_license_slug(spdx: str, slug: str) -> None:
    assert license_slug(spdx) == slug


def test_every_mapped_slug_is_the_registry_default() -> None:
    """A mapping only ever redirects to a *different* slug."""
    assert all(spdx.lower() != slug for spdx, slug in SPDX_TO_REGISTRY_SLUG.items())
