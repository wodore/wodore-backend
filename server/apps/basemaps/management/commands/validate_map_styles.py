"""Sweep every map style row against its profile's rules.

The subset walker and styl gate interactive edits (``MapLayer.clean()``)
and the seed upsert directly — but ORM writes
(``objects.create``/``update``) bypass both. This command is the CI
sweep (openspec style-profiles-subset D6): every ``profile=subset`` row
must pass the subset walker, every inline row the structural checks,
every inline row must carry its rules ``version``, and — when a styl
binary is on PATH — styl E-codes (minus each row's ignore list) fail
the sweep while W-codes are always reported. Nonzero exit names every
drift. Absent binary: styl silently skips (the CI tests job never
requires it).

Template-bound rows (openspec map-style-templates D9) are swept on
their EFFECTIVE document — the template bound to the row's values —
with the same stack, plus the schema checks that escaped gates can
break: the template's profile must equal the row's, the template must
record the rules version the bound documents report, the row's
``style_bindings`` must satisfy the template's ``bindings_schema``
(unknown keys, missing required keys, types, ranges) and the bound
document must carry no leftover ``{{layer.…}}`` token (a document that
cannot be produced at all fails naming the binder's reason). The
template's rules version and styl ignore list stand in for the row's
own, which bound rows leave empty.
"""

from __future__ import annotations

from typing import Any, override

from django.core.management.base import BaseCommand, CommandError
from django.db.models import Q

from server.apps.basemaps import binding
from server.apps.basemaps.models import MapLayer, MapStyleTemplate
from server.apps.basemaps.validation import (
    StyleValidationError,
    run_styl,
    validate_subset_style,
)
from server.apps.basemaps.validation import validate_style_spec as structural


def _template_problems(template: MapStyleTemplate) -> list[str]:
    """Shape of a template's ``bindings_schema`` (checked once per
    template per sweep — a broken schema would otherwise repeat on
    every row bound to it)."""
    return [
        f"template {template.slug}: {message}"
        for message in binding.schema_errors(template.bindings_schema)
    ]


def _bound_problems(
    layer: MapLayer, checked: dict[int, list[str]]
) -> tuple[list[str], dict[str, Any] | None]:
    """The bound row's schema-level problems and its bound document.

    Returns ``(problems, document)``: ``document`` is ``None`` when the
    document cannot be produced (its binder error is the one problem).
    """
    template = layer.style_template
    assert template is not None  # only called on bound rows
    if template.pk not in checked:
        checked[template.pk] = _template_problems(template)
    problems: list[str] = list(checked[template.pk])
    if layer.profile != template.profile:
        problems.append(
            f"profile mismatch: the row is {layer.profile!r} but binds a "
            f"{template.profile!r} template"
        )
    if not template.version:
        problems.append(
            "bound rows take their rules version from the template — "
            f"template {template.slug!r} records none"
        )
    problems.extend(
        binding.binding_schema_errors(template.binding_schema(), layer.style_bindings)
    )
    try:
        document = layer.effective_style()
    except binding.BindingError as exc:
        problems.append(f"bound document cannot be produced: {exc}")
        return problems, None
    leftover = binding.binding_tokens(document)
    if leftover:
        problems.append(
            "leftover binding token(s) in the bound document: "
            + ", ".join(sorted("{{layer." + key + "}}" for key in leftover))
        )
    return problems, document


class Command(BaseCommand):
    """Validate the style documents of all active map layers."""

    help = (
        "Sweep map styles: structural checks for every row, the subset "
        "whitelist for profile=subset rows, version presence for inline "
        "rows, the binding schema and leftover-token checks for "
        "template-bound rows, styl E-codes (when the binary is on PATH). "
        "Fails nonzero naming every violation."
    )

    @override
    def handle(self, *args: Any, **options: Any) -> None:
        failures: list[str] = []
        styl_ran = 0
        checked: dict[int, list[str]] = {}
        bound = 0
        layers = (
            MapLayer.objects.filter(is_active=True)
            .filter(Q(style__isnull=False) | Q(style_template__isnull=False))
            .select_related("style_template")
            .order_by("slug", "spec", "profile")
        )
        total = layers.count()
        for layer in layers:
            label = f"{layer.slug} [{layer.spec}/{layer.profile}]"
            if layer.style_template is not None:
                bound += 1
                problems, style = _bound_problems(layer, checked)
                if problems:
                    failures.extend(f"{label}: {problem}" for problem in problems)
                if style is None:
                    continue
            else:
                style = layer.effective_style()
                if style is None:  # the queryset filters style__isnull=False
                    continue
            try:
                structural(style)
                if layer.profile == MapLayer.Profile.subset:
                    validate_subset_style(style)
            except StyleValidationError as exc:
                failures.append(f"{label}: {exc}")
                continue
            if not layer.rules_version:
                # a template-bound row's missing version was reported
                # above, naming its template — "inline styles need a rules
                # version" would read wrong for a row that takes its
                # template's
                if layer.style_template is None:
                    failures.append(f"{label}: inline styles need a rules version")
            styl_result = run_styl(
                style, ignored_rules=layer.effective_styl_ignored or ()
            )
            if styl_result is None:
                continue
            styl_ran += 1
            if styl_result.errors:
                failures.append(f"{label}: styl: {'; '.join(styl_result.errors)}")
            # W-codes never block — but the sweep always surfaces them.
            for warning in styl_result.warnings:
                self.stdout.write(f"warning: {label}: styl: {warning}")
        if failures:
            for failure in failures:
                self.stderr.write(failure)
            count = len(failures)
            raise CommandError(f"{count} style violation(s)")
        self.stdout.write(
            f"all {total} style(s) valid ({bound} template-bound, styl ran on {styl_ran})"
        )
