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

The same two document checks run on INLINE rows (review round 3, nit 6
— the save gate ``MapLayer.clean()`` rejects both, an ORM write skips
it): a leftover binding token in a stored ``style`` fails the sweep,
and so does a parameter token the row does not link (the control would
never resolve).
"""

from __future__ import annotations

from typing import Any, override

from django.core.management.base import BaseCommand, CommandError
from django.db.models import Q

from server.apps.basemaps import binding, validation
from server.apps.basemaps.models import MapLayer, MapLayerParameter, MapStyleTemplate
from server.apps.basemaps.validation import (
    StyleValidationError,
    run_styl,
    validate_subset_style,
)
from server.apps.basemaps.validation import validate_style_spec as structural


def _leftover_problem(document: dict[str, Any], kind: str) -> str | None:
    """The failure for a produced document that still carries a binding
    token (``kind`` names the document: "bound document" or "inline
    style"), ``None`` when it carries none."""
    leftover = binding.binding_tokens(document)
    if not leftover:
        return None
    return f"leftover binding token(s) in the {kind}: " + ", ".join(
        sorted("{{layer." + key + "}}" for key in leftover)
    )


def _unlinked_parameter_problems(
    linked: set[str], document: dict[str, Any]
) -> list[str]:
    """Parameter tokens the document references that the row does not
    link — the token rule of ``MapLayer.clean()``, which an ORM write
    skips (review round 3, nit 6)."""
    unknown = validation.unknown_tokens(document) - linked
    if not unknown:
        return []
    return [
        "unlinked parameter token(s) — the row does not link a parameter "
        "its document references: "
        + ", ".join(sorted("{{" + slug + "}}" for slug in unknown))
    ]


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
    if document is None:  # pragma: no cover — a bound row always has a document
        problems.append("bound document could not be produced")
        return problems, None
    leftover = _leftover_problem(document, "bound document")
    if leftover is not None:
        problems.append(leftover)
    return problems, document


class Command(BaseCommand):
    """Validate the style documents of all active map layers."""

    help = (
        "Sweep map styles: structural checks for every row, the subset "
        "whitelist for profile=subset rows, version presence for inline "
        "rows, the binding schema and leftover-token checks for "
        "template-bound rows, leftover binding tokens and unlinked "
        "parameter tokens on every row, styl E-codes (when the binary is "
        "on PATH). Fails nonzero naming every violation."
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
        # the parameter links of every swept row, in one query
        linked: dict[int, set[str]] = {}
        for layer_id, slug in MapLayerParameter.objects.filter(
            layer__in=layers.values("pk")
        ).values_list("layer_id", "parameter__slug"):
            linked.setdefault(layer_id, set()).add(slug)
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
                # the save gate rejects both on an inline row; an ORM
                # write skips it (review round 3, nit 6)
                leftover = _leftover_problem(style, "inline style")
                if leftover is not None:
                    failures.append(f"{label}: {leftover}")
            failures.extend(
                f"{label}: {problem}"
                for problem in _unlinked_parameter_problems(
                    linked.get(layer.pk, set()), style
                )
            )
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
