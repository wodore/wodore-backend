"""Dump the seed's style documents to files (styl CI input).

The CI ``map-style-spec`` job validates every seed ``full``/``subset``
style against the real MapLibre style spec with the ``styl`` Rust binary
(github.com/navidnabi/styl). styl reads files, not Python objects —
this command walks the ``map_seed`` LAYERS definitions (no DB rows
needed; runs before any migrate) and writes one JSON per
``{slug}--{spec}--{profile}.json`` variant into the target directory.

Template-bound entries (openspec ``map-style-templates``) are BOUND here
from the code-side templates (``seed_lib.STYLE_TEMPLATES`` /
``STYLE_TEMPLATE_SCHEMAS``) with the entry's ``style_bindings`` — a
fresh seed serves exactly these documents, so both validators see what
production serves; file names are unchanged (still one file per bound
row). Presence blocks composed into the basemaps are bound the same way.

Skip rules (single source of truth: the seed definitions):

* rows whose effective ``styl_ignored_rules == ["*"]`` (external-derived
  styles) skip the dump AND are listed in ``_skipped.txt`` — the CI
  workflow mirrors that manifest onto the static ``fixtures/styles/``
  files (which carry no seed metadata), so no hardcoded slug list
  lives in the workflow.

``profile=subset`` variants ARE dumped: a subset document is a full
style by construction, and the CI ``map-style-spec`` job validates
every dumped file with BOTH the ``styl`` binary and the authoritative
``@maplibre/maplibre-gl-style-spec`` validator (the exact package the
frontend gates styles with — the 2026-11-06 staging incident shipped
an expression styl's ruleset does not implement, so styl alone passed
an invalid document).
"""

from __future__ import annotations

import json
from copy import deepcopy
from pathlib import Path
from typing import Any, override

from django.core.management.base import BaseCommand, CommandError

from server.apps.basemaps import binding
from server.apps.basemaps import seed_lib as lib
from server.apps.basemaps.management.commands.map_seed import LAYERS, PARAMETERS
from server.apps.basemaps.models import MapLayer
from server.apps.basemaps.resolution import resolve_tokens, strip_style_comments

#: Parameter slug → seed default (scalars AND whole expression
#: subtrees — opacity-curve defaults are interpolate expressions). The
#: dump resolves parameter tokens so BOTH validators see the document
#: form the frontend validates: resolved (styl rejects unresolved
#: ``{{opacity}}`` strings with E018; the frontend's own gate resolves
#: with defaults ∪ overrides before validating). ``{{env:…}}`` tokens
#: embedded in URL strings are left for serving-time resolution — a
#: string is valid in any URL position.
_PARAMETER_DEFAULTS: dict[str, Any] = {
    param["slug"]: param["default"] for param in PARAMETERS
}


def _effective_styl_ignored(variant: dict[str, Any], parent: dict[str, Any]) -> Any:
    return variant.get("styl_ignored_rules", parent.get("styl_ignored_rules"))


def _bind(
    slug: str,
    min_zoom: Any,
    max_zoom: Any,
    template_slug: str,
    profile: str,
    bindings: dict[str, Any],
) -> dict[str, Any]:
    """The code-side template ``template_slug``/``profile`` bound for one
    seed row's values — the document a fresh seed serves for the row."""
    key = (template_slug, profile)
    if key not in lib.STYLE_TEMPLATES:
        msg = (
            f"{slug}: binds style template {template_slug!r} [{profile}], which "
            "seed_lib.STYLE_TEMPLATES does not define"
        )
        raise CommandError(msg)
    schema = lib.STYLE_TEMPLATE_SCHEMAS.get(key)
    values = binding.effective_values(
        schema,
        bindings,
        binding.builtin_binding_values(slug, min_zoom, max_zoom),
    )
    try:
        return binding.bind_style(lib.STYLE_TEMPLATES[key], values)
    except binding.BindingError as exc:
        msg = f"{slug} [{profile}]: template {template_slug!r} cannot be bound: {exc}"
        raise CommandError(msg) from exc


def _document(
    parent: dict[str, Any], variant: dict[str, Any], profile: str
) -> dict[str, Any] | None:
    """The seed document of one entry/variant, as a fresh seed serves it:
    the inline ``style``, the code-side template bound with the entry's
    bindings — or ``None`` for an external ``style_url`` row. A variant
    that declares its own style source owns it outright (the seed's
    rule)."""
    own = any(key in variant for key in ("style", "style_url", "style_template"))
    owner = variant if own else parent
    if "style_template" in owner:
        bindings = owner.get("style_bindings")
        if not isinstance(bindings, dict):
            msg = f"{parent['slug']}: a template-bound entry needs its style_bindings"
            raise CommandError(msg)
        return _bind(
            parent["slug"],
            variant.get("min_zoom", parent.get("min_zoom")),
            variant.get("max_zoom", parent.get("max_zoom")),
            str(owner["style_template"]),
            profile,
            bindings,
        )
    style = owner.get("style")
    return deepcopy(style) if isinstance(style, dict) else None


def _presence_blocks(layers: list[dict[str, Any]]) -> list[tuple[str, dict[str, Any]]]:
    """The presence entries of the seed's LAYERS table as ``(slug,
    document)`` pairs in ``seed_lib.PRESENCE_SERVE_ORDER`` (the serve
    path's cross-family priority), so the families stack exactly as
    production stacks them. Keyed by slug: a style document's ``name``
    is optional in the style spec, so a block without one must not drop
    out of the validated document. Template-bound blocks are bound from
    the code-side template; a block without layers is not a block."""
    blocks: list[tuple[str, dict[str, Any]]] = []
    for entry in layers:
        if entry.get("role") != MapLayer.Role.presence:
            continue
        document = _document(entry, entry, entry.get("profile", MapLayer.Profile.full))
        if isinstance(document, dict) and document.get("layers"):
            blocks.append((entry["slug"], document))
    return sorted(blocks, key=lambda block: lib.presence_serve_key(block[0]))


class Command(BaseCommand):
    """Write every seed style (bound or inline, parameter-resolved) to files."""

    help = (
        "Dump the seed's map styles (ALL profiles, template-bound rows "
        "bound from the code-side templates, parameter tokens resolved to "
        "their defaults) to JSON files for external validation (styl + "
        "@maplibre/maplibre-gl-style-spec); writes _skipped.txt with the "
        "styl-ignored slugs. No database needed. "
        "Usage: dump_map_styles --out DIR"
    )

    @override
    def add_arguments(self, parser: Any) -> None:
        parser.add_argument(
            "--out",
            required=True,
            help="Target directory (created if missing)",
        )

    @override
    def handle(self, *args: Any, **options: Any) -> None:
        out = Path(str(options["out"]))
        out.mkdir(parents=True, exist_ok=True)
        written = 0
        skipped: list[str] = []
        # Presence-layer styles (role=presence rows) — the dump must
        # write the COMPOSED basemap documents (the served shape), or
        # the CI validators would never see the injected layers. Same
        # collector as the serve path (Opus B1/B2: one source of
        # truth); the LAYERS list carries the presence entries.
        blocks = _presence_blocks(LAYERS)
        for parent in LAYERS:
            variants = [parent, *parent.get("variants", [])]
            for variant in variants:
                profile = str(
                    variant.get("profile", parent.get("profile", MapLayer.Profile.full))
                )
                style = _document(parent, variant, profile)
                if style is None:
                    continue
                if parent.get("role") == MapLayer.Role.basemap and blocks:
                    # mirror the serve path's M2M selection: the
                    # entry's presence_layers refs (slugs) filter the
                    # composed blocks; absent key = ALL (dev dump
                    # convenience — the serve path is authoritative)
                    wanted = variant.get(
                        "presence_layers",
                        parent.get("presence_layers"),
                    )
                    if wanted is None:
                        chosen = [block for _slug, block in blocks]
                    else:
                        # wanted carries the presence row SLUGS
                        chosen = [block for slug, block in blocks if slug in wanted]
                    if chosen:
                        anchors = variant.get("anchors", parent.get("anchors"))
                        style = lib.compose_basemap_style(
                            style, chosen, anchors=anchors
                        )
                spec = str(variant.get("spec", MapLayer.Spec.medium))
                if _effective_styl_ignored(variant, parent) == ["*"]:
                    skipped.append(parent["slug"])
                    self.stdout.write(
                        f"styl-skipped (still written + composed, so the "
                        f"MapLibre validator sees the real document): "
                        f"{parent['slug']}"
                    )
                name = f"{parent['slug']}--{spec}--{profile}.json"
                target = out / name
                resolved = resolve_tokens(
                    strip_style_comments(style), _PARAMETER_DEFAULTS
                )
                target.write_text(json.dumps(resolved, indent=2, sort_keys=True))
                self.stdout.write(f"wrote {name}")
                written += 1
        (out / "_skipped.txt").write_text("\n".join(sorted(set(skipped))))
        if not written:
            raise CommandError("no seed styles found to dump")
        self.stdout.write(self.style.SUCCESS(f"{written} style(s) dumped to {out}"))
