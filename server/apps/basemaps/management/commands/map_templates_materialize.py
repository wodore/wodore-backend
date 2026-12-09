"""Materialize every template-bound map layer into an inline style document.

Rollback step 1 of openspec ``map-style-templates`` (design D8) — the
SCHEMA-NEUTRAL counterpart of migration 0019's materializing reverse. Run
it with THIS change's image still deployed, before deploying the previous
image: every row that binds a style template gets its bound document as
its own inline ``style`` together with the template's rules ``version``
and styl ignore list, and loses the template reference and its bindings.

Nothing else changes — no migration, no schema change — and both the
current three-way style-source constraint and the previous
``style_xor_style_url`` hold for every row afterwards, so the previous
image (which ignores the extra columns) serves identical documents.

The seed fingerprint follows the content: a row that still hashed to its
recorded digest as a bound row gets the digest of the inline document it
receives, so a later roll-forward (this image again) reads it as
untouched since the last seed and binds it again (0 detached). A row that
was customized before the rollback keeps its stale fingerprint and is
reported as detached on the roll-forward: ``map_seed --force-styles"
re-attaches it.

Usage::

    app map_templates_materialize      # every template-bound row

Idempotent: a second run finds no bound row and says so. A row whose
bound document cannot be produced (a leftover token, a missing required
binding, …) is reported, left bound, and makes the command exit nonzero —
fix the row or its template and run again. After the previous image is
deployed, that image's ``map_seed`` is optional and DESTRUCTIVE (it has no
ownership rule; it rewrites every style WITHOUT touching the fingerprints
the rows carry — so a roll-forward AFTER that step needs ``map_seed
--force-styles`` for every seed row, or ``migrate basemaps 0018`` first
with the old schema, where the rows are claimed like a first run); orphan
``*-presence`` rows can simply be deleted.
"""

from __future__ import annotations

from typing import Any, override

from django_admin_runner import register_command

from django.core.management.base import BaseCommand, CommandError

from server.apps.basemaps.binding import materialize_bound_layers
from server.apps.basemaps.models import MapLayer


@register_command(group="Basemaps")
class Command(BaseCommand):
    """Bound rows → inline rows, without any schema change (rollback step 1)."""

    help = (
        "Materialize every template-bound map layer into an inline style "
        "document (the template's rules version and styl ignore list; "
        "template reference and bindings cleared). Schema-neutral rollback "
        "step — idempotent."
    )

    @override
    def handle(self, *args: Any, **options: Any) -> None:
        rows = materialize_bound_layers(MapLayer)
        if not rows:
            self.stdout.write("No template-bound rows — nothing to materialize.")
            return
        for row in rows:
            label = f"{row.slug} [{row.spec}/{row.profile}]"
            if row.error is None:
                self.stdout.write(
                    self.style.SUCCESS(f"materialized {label} ← {row.template}")
                )
            else:
                self.stderr.write(
                    self.style.ERROR(
                        f"NOT materialized {label} ← {row.template}: {row.error}"
                    )
                )
        done = sum(1 for row in rows if row.error is None)
        self.stdout.write(
            self.style.SUCCESS(
                f"{done} of {len(rows)} template-bound row(s) materialized "
                "into inline styles."
            )
        )
        seeded = sum(1 for row in rows if row.seeded)
        if seeded != done:
            self.stdout.write(
                f"  {seeded} row(s) keep a matching seed fingerprint — the next "
                "seed run of this image binds them again; "
                f"{done - seeded} customized row(s) keep a stale one and read "
                "as detached then (map_seed --force-styles re-attaches)."
            )
        if done < len(rows):
            failed = len(rows) - done
            raise CommandError(
                f"{failed} template-bound row(s) could not be materialized — "
                "left bound (see above); fix the binding and run again."
            )
