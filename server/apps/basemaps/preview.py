"""Live style preview endpoint + linting for the basemaps admin.

The change form posts the CURRENT editor content (not the saved row)
here; this endpoint runs the same serve-time pipeline the style
endpoint uses (env token resolution, parameter token resolution, URL
absolutization) plus the basemap composition for overlays, then
returns:

* the renderable MapLibre style document
* styl findings (via the existing ``validation.run_styl`` helper)
* subset walker findings (for subset-profile rows or any document)
* the resolved basemap's slug (when an overlay asked for one)

The admin widget debounces editor changes and re-posts here; the
MapLibre canvas does a diff-based setStyle() with the returned
document; the lint findings highlight gutter lines in the editor.

Three request shapes (openspec ``map-style-templates``, design D11 —
templates keep today's live-editing model: the browser posts the unsaved
content, the server BINDS, lints, resolves and composes, the browser
renders):

* **inline layer** — ``{style_json, basemap_slug, profile, slug,
  object_id, parameter_values}``: today's contract, unchanged.
* **bound layer** — ``{object_id, bindings_json, basemap_slug,
  parameter_values}``: the row's STORED template bound with the edited
  bindings (unsaved content), linted as that bound document, resolved
  with the row's parameter values and composed. The response adds the
  bound document (read-only in the editor) and the variables panel
  (the template's schema × the row's values).
* **template** — ``{template_id | null, document_json,
  bindings_schema_json, profile, version, styl_ignored_rules,
  subject_layer_id | null, binding_values, basemap_slug,
  parameter_values}``: the unsaved template text bound for the chosen
  subject layer (its stored bindings, the panel's ``binding_values``
  winning), or with the schema defaults when no subject is given. A
  token the subject does not provide is a lint error naming it;
  findings of a bound document carry the JSON ``path`` of the offending
  node (only JSON parse errors have editor line numbers).

Permissions: the template preview needs the CHANGE permission on style
templates, the layer shapes the CHANGE permission on map layers — both
resolve environment secrets (API keys), so read-only staff get 403.
"""

from __future__ import annotations

import json
import re
from typing import Any

from django.http import HttpRequest, HttpResponse, JsonResponse
from django.views.decorators.http import require_POST

from server.apps.basemaps import binding
from server.apps.basemaps.api import basemap_composition
from server.apps.basemaps.models import MapLayer, MapStyleTemplate
from server.apps.basemaps.resolution import (
    absolutize_urls,
    resolve_setting,
    resolve_tokens,
    substitute_env_tree,
)
from server.apps.basemaps.seed_lib import (
    KEEPER_LABEL_PREFIXES,
    compose_basemap_style,
    presence_layer_prefix,
)
from server.apps.basemaps.validation import (
    StyleValidationError,
    run_styl,
    validate_style_spec,
    validate_subset_style,
)

#: ``E003 sources.roads: …`` — a styl message: code, space, path, colon.
_STYL_PATH_RE = re.compile(r"^[EW]\d+\s+(\S+):\s")

#: ``layers[2].paint.x: …`` — a subset-walker message: path, colon.
_WALKER_PATH_RE = re.compile(r"^(\S+):\s")


def _normalize_sprite(doc: dict[str, Any]) -> dict[str, Any]:
    """Normalize the sprite field to array-of-dicts (spec allows str)."""
    sprite = doc.get("sprite")
    if isinstance(sprite, str):
        doc["sprite"] = [{"id": "default", "url": sprite}]
    elif sprite is None:
        empty_sprite: list[dict[str, str]] = []
        doc["sprite"] = empty_sprite
    return doc


def _finding(
    source: str,
    severity: str,
    message: str,
    *,
    line: int | None = None,
    path: str | None = None,
    key: str | None = None,
) -> dict[str, Any]:
    """One lint finding as the editor consumes it. ``path`` locates a
    finding in a BOUND document (``$.sources.wd-x.tiles[0]``) — the
    template editor has no line for it, there is no reverse mapping
    from a bound node to the template text; ``line`` is set only for
    JSON parse errors of the editor's own text."""
    finding: dict[str, Any] = {
        "source": source,
        "severity": severity,
        "line": line,
        "message": message,
        "path": path,
    }
    if key is not None:
        finding["key"] = key
    return finding


def _split_path(message: str, pattern: re.Pattern[str]) -> tuple[str | None, str]:
    """Best-effort ``(path, rest)`` split of a validator message."""
    match = pattern.match(message)
    if match is None:
        return None, message
    return match.group(1), message[match.end() :].strip() or message


def _styl_findings(
    doc: dict[str, Any], ignored_rules: list[str] | None
) -> list[dict[str, Any]]:
    """Run the styl linter via the existing helper; return findings."""
    ignored: list[str] = ignored_rules or []
    if ignored == ["*"]:
        return []  # wholesale skip (external-derived styles)
    result = run_styl(doc, ignored)
    if result is None:
        return []
    findings: list[dict[str, Any]] = []
    for msg in result.errors:
        path, _rest = _split_path(msg, _STYL_PATH_RE)
        findings.append(_finding("styl", "error", msg, path=path))
    for msg in result.warnings:
        path, _rest = _split_path(msg, _STYL_PATH_RE)
        findings.append(_finding("styl", "warning", msg, path=path))
    return findings


def _walker_findings(doc: dict[str, Any]) -> list[dict[str, Any]]:
    """Run the subset walker; return findings (always — any doc)."""
    try:
        validate_subset_style(doc)
        return []
    except Exception as exc:  # noqa: BLE004
        messages = str(exc).split("; ")
        return [
            _finding(
                "subset",
                "error",
                msg.strip(),
                path=_split_path(msg.strip(), _WALKER_PATH_RE)[0],
            )
            for msg in messages
            if msg.strip()
        ]


def _spec_findings(doc: dict[str, Any]) -> list[dict[str, Any]]:
    """Structural checks (version 8, sources object, layer shapes) of a
    bound document — a template edit can break the shape of every bound
    layer; the inline path keeps its styl + walker contract."""
    try:
        validate_style_spec(doc)
    except StyleValidationError as exc:
        return [_finding("spec", "error", str(exc))]
    return []


def _profile_lint(
    doc: dict[str, Any], profile: str, styl_ignored: list[str] | None
) -> list[dict[str, Any]]:
    """styl + walker of one document; walker findings are informational
    for full-profile documents (the subset whitelist is a stricter
    contract, useful to see), errors for subset rows (as today)."""
    lint = _styl_findings(doc, styl_ignored)
    if profile != "subset":
        walker = _walker_findings(doc)
        for finding in walker:
            finding["severity"] = "info"
        lint += walker
    else:
        lint += _walker_findings(doc)
    return lint


def _resolve_document(
    doc: dict[str, Any],
    layer: MapLayer | None,
    tile_url: str,
    parameter_overrides: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Resolve a document through the serve-time pipeline.

    ``parameter_overrides`` (the editor's Parameters panel) win over
    the row's authored/serve-time values — live experimentation
    without saving.
    """
    from .resolution import strip_style_comments

    resolved = strip_style_comments(substitute_env_tree(doc))
    # Parameter tokens: the row's authored defaults, or empty for a
    # document that has no row yet (live editing before save)
    if layer is not None and layer.pk:
        values = layer.authored_parameter_values()
        for link in layer.layer_parameters.select_related("parameter"):
            if values.get(link.parameter.slug) is None:
                served = link.parameter.serve_time_value()
                if served is not None:
                    values[link.parameter.slug] = served
    else:
        values: dict[str, Any] = {}
    if parameter_overrides:
        values.update(parameter_overrides)
    resolved = resolve_tokens(resolved, values)
    api_url = ""
    resolved = absolutize_urls(resolved, tile_url, api_url=api_url)
    return _normalize_sprite(resolved)


def _layer_parameters_info(layer: MapLayer | None) -> list[dict[str, Any]]:
    """The layer's parameter panel data (editor UI): slug, kind, and
    the effective value the preview currently resolves tokens with."""
    if layer is None or not layer.pk:
        return []
    authored = layer.authored_parameter_values()
    info: list[dict[str, Any]] = []
    for link in layer.layer_parameters.select_related("parameter").order_by(
        "parameter__slug"
    ):
        param = link.parameter
        value = authored.get(param.slug)
        if value is None and link.default_override is not None:
            value = link.default_override
        if value is None:
            value = param.serve_time_value()
        info.append(
            {
                "slug": param.slug,
                "kind": param.kind,
                "value": value,
            }
        )
    return info


def _compose_overlay_on_basemap(
    overlay_doc: dict[str, Any],
    overlay_layer: MapLayer | None,
    basemap_slug: str,
    tile_url: str,
) -> tuple[dict[str, Any], str | None, list[dict[str, str]]]:
    """Compose an overlay on a basemap for preview (frontend parity).

    ``overlay_layer`` is the row the document belongs to (its role
    decides the presence handling); ``None`` for a document without a
    row — a template previewed with the schema defaults."""
    basemap = MapLayer.pick_variant(
        MapLayer.objects.filter(
            slug=basemap_slug, role=MapLayer.Role.basemap, is_active=True
        ),
        spec=None,
        profile=MapLayer.Profile.full,
    )
    if basemap is None or not _has_document(basemap):
        return overlay_doc, None, []

    # S1 fix: compose blocks FIRST (on the raw basemap document),
    # THEN resolve — the blocks carry {{env:…}} tokens that the
    # serve-time pipeline must resolve too (the old order left them
    # as literal tokens MapLibre can't fetch)
    basemap_doc = dict(basemap.effective_style() or {})

    # A PRESENCE row edits its own layers: the composition must not
    # also contribute the stored copy of that row, or every layer id
    # appears twice once the editor's document is appended below.
    editing_presence = (
        overlay_layer is not None and overlay_layer.role == MapLayer.Role.presence
    )
    all_blocks, _inputs = basemap_composition(
        basemap,
        exclude_pk=(
            overlay_layer.pk
            if overlay_layer is not None
            and overlay_layer.role == MapLayer.Role.presence
            else None
        ),
    )
    if all_blocks:
        basemap_doc = compose_basemap_style(
            basemap_doc, all_blocks, anchors=basemap.anchors
        )
    # An interactive overlay replaces its family's presence (stripped by
    # prefix); a presence row replaces itself (excluded above).
    overlay_prefix = (
        ""
        if editing_presence
        else _overlay_block_prefix(overlay_layer)
        if overlay_layer is not None
        else ""
    )
    if overlay_prefix:
        basemap_doc["layers"] = [
            layer
            for layer in basemap_doc.get("layers", [])
            if not str(layer.get("id", "")).startswith(overlay_prefix)
        ]

    # NOW resolve the composed basemap (env + parameter tokens + URL
    # absolutization — everything, including the block URLs)
    basemap_doc = _resolve_document(basemap_doc, basemap, tile_url)

    # Append the overlay's sources/sprite/layers on top
    compose_warnings: list[dict[str, str]] = []
    for key, source in (overlay_doc.get("sources") or {}).items():
        existing = basemap_doc.setdefault("sources", {}).get(key)
        if existing is not None and existing != source:
            compose_warnings.append(
                {
                    "source": "compose",
                    "severity": "warning",
                    "message": f"source id '{key}' exists in the basemap with a different "
                    "definition — the basemap's wins; icon/tile lookups may miss",
                }
            )
        else:
            basemap_doc["sources"].setdefault(key, source)
    overlay_sprite = overlay_doc.get("sprite") or []
    if isinstance(overlay_sprite, str):
        overlay_sprite = [{"id": "default", "url": overlay_sprite}]

    # MapLibre rejects duplicate sprite URLs in one style. The overlay
    # and the basemap block for the same content family (transport, …)
    # share a sprite URL under different ids: drop the basemap entries
    # whose URL an overlay sprite also brings — but only when no
    # REMAINING layer still references them ("<id>:" icon/pattern
    # references); the prefix filter above usually removed their
    # layers, yet basemap-native layers may legitimately use them.
    def _sprite_still_referenced(layers: list[dict[str, Any]], sid: str) -> bool:
        needle = sid + ":"
        return any(needle in json.dumps(layer) for layer in layers)

    overlay_urls = {
        s.get("url") for s in overlay_sprite if isinstance(s, dict) and s.get("url")
    }
    if overlay_urls and basemap_doc.get("sprite"):
        basemap_doc["sprite"] = [
            s
            for s in basemap_doc["sprite"]
            if not (
                isinstance(s, dict)
                and s.get("url") in overlay_urls
                and s.get("id")
                and not _sprite_still_referenced(
                    basemap_doc.get("layers") or [], str(s["id"])
                )
            )
        ]
    # The overlay is the document being edited — on an id collision its
    # sprite replaces the basemap's entry (with a warning: basemap
    # layers referencing that id now resolve against the overlay sheet)
    existing_ids = {
        s.get("id") for s in (basemap_doc.get("sprite") or []) if isinstance(s, dict)
    }
    for sprite in overlay_sprite:
        if not (isinstance(sprite, dict) and sprite.get("id")):
            continue
        sid = str(sprite["id"])
        if sid in existing_ids:
            basemap_doc["sprite"] = [
                s for s in basemap_doc["sprite"] if s.get("id") != sid
            ]
            compose_warnings.append(
                {
                    "source": "compose",
                    "severity": "warning",
                    "message": f"sprite id '{sid}' collides between basemap and overlay — "
                    "the overlay's sheet wins",
                }
            )
        basemap_doc.setdefault("sprite", []).append(sprite)
    # Overlay layers insert BELOW the main-label strata (owner
    # 2026-11-23: icons render BEHIND major city/peak labels — the
    # labels paint over the icons instead of the reverse). The first
    # keeper-label layer (place rank 1/2, peaks — ONE definition shared
    # with the serve-time composition) marks the insertion point;
    # appended at the end only when no keeper exists.
    overlay_layers = list(overlay_doc.get("layers") or [])
    target_layers = basemap_doc.setdefault("layers", [])
    insert_at = next(
        (
            i
            for i, layer in enumerate(target_layers)
            if str(layer.get("id", "")).startswith(KEEPER_LABEL_PREFIXES)
        ),
        len(target_layers),
    )
    if editing_presence:
        assert overlay_layer is not None  # editing_presence implies a row
        # Serve order is slug order: the edited row's layers go BELOW the
        # composed families whose slug sorts after it (editing the
        # accommodations presence puts it under transport, as served) and
        # above the rest — not simply on top of the other family.
        later = list(
            basemap.presence_layers.filter(is_active=True)
            .exclude(pk=overlay_layer.pk)
            .filter(slug__gt=overlay_layer.slug)
            .values_list("slug", flat=True)
        )
        insert_at = min(
            (
                i
                for i, layer in enumerate(target_layers)
                if any(
                    str(layer.get("id", "")).startswith(presence_layer_prefix(slug))
                    for slug in later
                )
            ),
            default=insert_at,
        )
    target_layers[insert_at:insert_at] = overlay_layers
    if overlay_doc.get("glyphs"):
        basemap_doc.setdefault("glyphs", overlay_doc["glyphs"])

    return (
        basemap_doc,
        basemap.slug,
        [
            {"source": w["source"], "severity": w["severity"], "message": w["message"]}
            for w in compose_warnings
        ],
    )


def _has_document(layer: MapLayer) -> bool:
    """True when the basemap row serves a document of ours (inline or
    template-bound) — the preview composes on it."""
    if layer.style is not None:
        return True
    return layer.style_template is not None


def _overlay_block_prefix(layer: MapLayer | None) -> str:
    """The ``wd-basemap-<family>-`` prefix of the overlay family's PASSIVE
    presence layers (seed_lib ``presence_layer_prefix`` — the namespace
    the frontend's always-replace contract hides while the overlay is
    on). The preview strips it from the composed basemap so the
    previewed overlay replaces its presence, as on the live map. A
    family without a presence simply has no layer under its prefix;
    ``None`` (no row) has no family."""
    if layer is None:
        return ""
    return presence_layer_prefix(layer.slug)


# ── Request plumbing ─────────────────────────────────────────────────


def _has_change_perm(request: HttpRequest, perm: str) -> bool:
    """``has_perm`` on the runtime user (custom model) — getattr bridges
    the type gap: the stubs type request.user as AbstractBaseUser which
    does not declare has_perm (only the concrete User classes do)."""
    checker = getattr(request.user, "has_perm", None)
    if checker is None:
        return False
    return bool(checker(perm))


def _int_or_none(value: Any) -> int | None:
    """json.loads can deliver floats/strings ("1_0", "１") — never let
    them reach the ORM as pk lookups."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _parse_json_text(text: str) -> tuple[Any, dict[str, Any] | None]:
    """Parse one editor textarea; a parse error is a finding with its
    line (the only findings that have one)."""
    try:
        return json.loads(text), None
    except json.JSONDecodeError as exc:
        return None, _finding("json", "error", exc.msg, line=exc.lineno)


def _variables_panel(
    schema: Any, values: dict[str, Any], stored: dict[str, Any] | None
) -> list[dict[str, Any]]:
    """One row per declared key of a ``bindings_schema`` for the editor's
    variables panel: type, default, description, the value the preview
    binds with (after defaults and panel overrides) and whether that
    value is PROVIDED — a declared key without a default that nothing
    provides is what the binder reports as missing."""
    rows: list[dict[str, Any]] = []
    if not isinstance(schema, dict):
        return rows
    for key in sorted(binding.declared_binding_keys(schema)):
        entry = schema[key]
        if not isinstance(entry, dict):
            continue
        rows.append(
            {
                "key": key,
                "type": entry.get("type"),
                "default": entry.get("default"),
                "has_default": "default" in entry,
                "description": entry.get("description") or "",
                "value": values.get(key),
                "provided": key in values,
                "stored": stored.get(key) if isinstance(stored, dict) else None,
                "is_stored": isinstance(stored, dict) and key in stored,
            }
        )
    return rows


def _binding_failure(exc: binding.BindingError) -> dict[str, Any]:
    """A binder error as the preview's error response: the lint finding
    names the key and the path (design D11 — findings by path)."""
    return {
        "error": str(exc),
        "lint": [
            _finding("binding", "error", str(exc), path=exc.path or None, key=exc.key)
        ],
    }


def _preview_shape(body: dict[str, Any]) -> str:
    """Which preview shape a request body asks for.

    ``shape`` (``template`` | ``bound`` | ``layer``) selects it
    explicitly — the shared editor JS sends its mode. Without it the
    shape is inferred from the keys present: the inline contract (which
    predates the other two) always carries ``style_json``;
    ``document_json``/``template_json``/``subject_layer_id``/
    ``binding_values`` → template; else ``bindings_json`` or a row
    ``object_id`` → bound; else ``template_id`` → template; anything
    else → inline layer.
    """
    shape = body.get("shape")
    if shape in ("template", "bound", "layer"):
        return str(shape)
    template_keys = (
        "document_json",
        "template_json",
        "subject_layer_id",
        "binding_values",
    )
    if "style_json" in body:
        return "layer"
    if any(key in body for key in template_keys):
        return "template"
    if "bindings_json" in body or "object_id" in body:
        return "bound"
    if "template_id" in body:
        return "template"
    return "layer"


def _preview_template(body: dict[str, Any]) -> JsonResponse:
    """Template shape: the unsaved template text bound for the subject
    (or the schema defaults), linted, resolved, composed."""
    template_id = _int_or_none(body.get("template_id"))
    stored = (
        MapStyleTemplate.objects.filter(pk=template_id).first() if template_id else None
    )

    # Unsaved content wins over the stored row (the editor posts its text).
    document: Any = stored.document if stored is not None else None
    raw_document = body.get("document_json")
    if isinstance(raw_document, str) and raw_document.strip():
        document, failure = _parse_json_text(raw_document)
        if failure is not None:
            return JsonResponse(
                {"error": "JSON parse error in document", "lint": [failure]}
            )
    if document is None:
        return JsonResponse(
            {"error": "document_json is required for an unsaved template"}, status=400
        )

    schema: Any = stored.bindings_schema if stored is not None else None
    raw_schema = body.get("bindings_schema_json")
    if isinstance(raw_schema, str) and raw_schema.strip():
        schema, failure = _parse_json_text(raw_schema)
        if failure is not None:
            return JsonResponse(
                {
                    "error": "JSON parse error in bindings_schema",
                    "lint": [failure],
                }
            )

    profile = body.get("profile") or (stored.profile if stored is not None else "")
    styl_ignored = body.get("styl_ignored_rules")
    if styl_ignored is None and stored is not None:
        styl_ignored = stored.styl_ignored_rules
    if not isinstance(styl_ignored, list):
        styl_ignored = None

    # The subject: a bound layer whose stored bindings preview the
    # template (its built-ins always come from the row).
    subject_id = _int_or_none(body.get("subject_layer_id"))
    subject = (
        MapLayer.objects.select_related("style_template").filter(pk=subject_id).first()
        if subject_id
        else None
    )
    stored_bindings: dict[str, Any] | None = None
    if subject is not None:
        stored_bindings = (
            dict(subject.style_bindings)
            if isinstance(subject.style_bindings, dict)
            else {}
        )
        builtins = binding.builtin_binding_values(
            subject.slug, subject.min_zoom, subject.max_zoom
        )
    else:
        # Defaults-only (no layer binds the template yet): placeholder
        # built-ins, as the model's own defaults-only validation does.
        builtins = binding.builtin_binding_values(
            (stored.slug if stored is not None else "") or "template", 0.0, 24.0
        )
    raw_overrides = body.get("binding_values")
    overrides: dict[str, Any] = raw_overrides if isinstance(raw_overrides, dict) else {}
    edited: dict[str, Any] = {**(stored_bindings or {}), **overrides}
    values = binding.effective_values(schema, edited, builtins)

    variables = _variables_panel(schema, values, stored_bindings)
    if not isinstance(document, dict):
        return JsonResponse(
            {
                "error": "template document must be a JSON object",
                "lint": [
                    _finding(
                        "spec",
                        "error",
                        "the template document must be a JSON object",
                        path="$",
                    )
                ],
                "variables": variables,
            }
        )
    try:
        bound = binding.bind_style(document, values)
    except binding.BindingError as exc:
        response = _binding_failure(exc)
        response["variables"] = variables
        return JsonResponse(response)

    lint = _spec_findings(bound) + _profile_lint(bound, profile, styl_ignored)

    tile_url = resolve_setting("MARTIN_TILE_URL")
    parameter_values = body.get("parameter_values")
    if not isinstance(parameter_values, dict):
        parameter_values = None
    resolved = _resolve_document(bound, subject, tile_url, parameter_values)

    basemap_used = None
    basemap_slug = body.get("basemap_slug") or None
    if basemap_slug:
        resolved, basemap_used, compose_warnings = _compose_overlay_on_basemap(
            resolved, subject, basemap_slug, tile_url
        )
        lint = compose_warnings + lint

    return JsonResponse(
        {
            "style": resolved,
            "lint": lint,
            "basemap": basemap_used,
            "parameters": _layer_parameters_info(subject),
            "variables": variables,
            "bound": bound,
            "subject": subject.pk if subject is not None else None,
            "profile": profile,
        }
    )


def _preview_bound(body: dict[str, Any]) -> JsonResponse:
    """Bound-layer shape: the row's stored template bound with the edited
    bindings, linted as that document, resolved, composed."""
    object_id = _int_or_none(body.get("object_id"))
    layer = (
        MapLayer.objects.select_related("style_template").filter(pk=object_id).first()
        if object_id
        else None
    )
    if layer is None or layer.style_template is None:
        return JsonResponse(
            {"error": "not a template-bound layer", "lint": []}, status=400
        )
    template = layer.style_template
    assert template is not None  # narrowed above

    edited: dict[str, Any] = {}
    parsed, failure = _parse_json_text(body.get("bindings_json") or "{}")
    if failure is not None:
        return JsonResponse(
            {"error": "JSON parse error in bindings", "lint": [failure]}
        )
    if isinstance(parsed, dict):
        edited = parsed
    elif parsed is not None:
        return JsonResponse(
            {
                "error": "bindings must be a JSON object",
                "lint": [
                    _finding(
                        "binding",
                        "error",
                        "bindings must be a JSON object",
                        path="$",
                    )
                ],
            }
        )

    builtins = binding.builtin_binding_values(
        layer.slug, layer.min_zoom, layer.max_zoom
    )
    values = binding.effective_values(template.bindings_schema, edited, builtins)
    variables = _variables_panel(template.bindings_schema, values, edited)
    try:
        bound = binding.bind_style(template.document, values)
    except binding.BindingError as exc:
        response = _binding_failure(exc)
        response["variables"] = variables
        return JsonResponse(response)

    lint = _spec_findings(bound) + _profile_lint(
        bound, layer.profile, template.styl_ignored_rules
    )

    tile_url = resolve_setting("MARTIN_TILE_URL")
    parameter_values = body.get("parameter_values")
    if not isinstance(parameter_values, dict):
        parameter_values = None
    resolved = _resolve_document(bound, layer, tile_url, parameter_values)

    basemap_used = None
    basemap_slug = body.get("basemap_slug") or None
    if basemap_slug:
        resolved, basemap_used, compose_warnings = _compose_overlay_on_basemap(
            resolved, layer, basemap_slug, tile_url
        )
        lint = compose_warnings + lint

    return JsonResponse(
        {
            "style": resolved,
            "lint": lint,
            "basemap": basemap_used,
            "parameters": _layer_parameters_info(layer),
            "variables": variables,
            "bound": bound,
            "profile": layer.profile,
        }
    )


def _preview_inline_layer(body: dict[str, Any]) -> JsonResponse:
    """Inline-layer shape — today's contract, unchanged."""
    raw_style = body.get("style_json", "")
    basemap_slug = body.get("basemap_slug") or None
    profile = body.get("profile", "")
    slug = body.get("slug", "")
    parameter_values = body.get("parameter_values")
    if parameter_values is not None and not isinstance(parameter_values, dict):
        parameter_values = None
    object_id = _int_or_none(body.get("object_id"))

    # Find the row (may be None for unsaved — live editing)
    layer: MapLayer | None = None
    if object_id:
        layer = MapLayer.objects.filter(pk=object_id).first()
    elif slug:
        layer = MapLayer.objects.filter(slug=slug).first()

    # Parse the editor content
    try:
        doc = json.loads(raw_style)
    except json.JSONDecodeError as exc:
        return JsonResponse(
            {
                "error": f"JSON parse error: {exc}",
                "lint": [
                    {
                        "source": "json",
                        "severity": "error",
                        "line": exc.lineno,
                        "message": exc.msg,
                    }
                ],
            }
        )

    if not isinstance(doc, dict):
        return JsonResponse(
            {
                "error": "style must be a JSON object",
                "lint": [
                    {
                        "source": "json",
                        "severity": "error",
                        "line": None,
                        "message": "top-level document must be an object",
                    }
                ],
            }
        )

    # Lint
    styl_ignored = (layer.styl_ignored_rules if layer else None) or []
    lint = _styl_findings(doc, styl_ignored)
    if profile != "subset":
        walker = _walker_findings(doc)
        for w in walker:
            w["severity"] = "info"
        lint += walker
    else:
        lint += _walker_findings(doc)

    tile_url = resolve_setting("MARTIN_TILE_URL")
    resolved = _resolve_document(doc, layer, tile_url, parameter_values)

    # For overlays: compose on the requested basemap
    basemap_used = None
    if basemap_slug and layer is not None:
        resolved, basemap_used, compose_warnings = _compose_overlay_on_basemap(
            resolved, layer, basemap_slug, tile_url
        )
        lint = compose_warnings + lint

    return JsonResponse(
        {
            "style": resolved,
            "lint": lint,
            "basemap": basemap_used,
            "parameters": _layer_parameters_info(layer),
        }
    )


@require_POST
def preview_live(request: HttpRequest) -> HttpResponse:
    """POST body — one of three shapes (module docstring):

    * inline layer: ``{style_json: str, basemap_slug, profile, slug,
      object_id, parameter_values}``
    * bound layer: ``{object_id, bindings_json: str, basemap_slug,
      parameter_values}``
    * template: ``{template_id | null, document_json, bindings_schema_json,
      profile, styl_ignored_rules, subject_layer_id | null,
      binding_values, basemap_slug, parameter_values}``

    CSRF: the editor posts with ``X-CSRFToken`` carrying the form's
    ``csrfmiddlewaretoken`` value — Django's CSRF validator accepts
    the masked form token in the header, so the standard flow works
    despite ``CSRF_COOKIE_HTTPONLY=True`` (the cookie itself never
    needs to be readable).
    """
    # Permission: CHANGE permission — not just staff. The endpoint
    # resolves env tokens (including API keys) and must not leak them
    # to read-only staff (Opus review B2). NOTE: the isinstance check
    # against django.contrib.auth.models.User was WRONG — this project
    # uses a CUSTOM user model (accounts.User); has_perm works on both,
    # no isinstance needed.
    if not request.user.is_authenticated:
        return JsonResponse({"error": "Authentication required"}, status=403)

    try:
        body = json.loads(request.body)
    except (json.JSONDecodeError, KeyError):
        return JsonResponse({"error": "invalid JSON body"}, status=400)
    if not isinstance(body, dict):
        return JsonResponse({"error": "invalid JSON body"}, status=400)

    shape = _preview_shape(body)
    is_template = shape == "template"
    is_bound = shape == "bound"
    perm = (
        "basemaps.change_mapstyletemplate"
        if is_template
        else "basemaps.change_maplayer"
    )
    if not _has_change_perm(request, perm):
        return JsonResponse(
            {"error": f"You need change permission ({perm})"}, status=403
        )

    if is_template:
        # ``template_json``: the whole unsaved template as one object.
        merged = dict(body)
        template_json = body.get("template_json")
        if isinstance(template_json, dict):
            for key in (
                "document",
                "bindings_schema",
                "profile",
                "version",
                "styl_ignored_rules",
            ):
                if key in template_json:
                    merged[key] = template_json[key]
            merged["document_json"] = json.dumps(template_json.get("document"))
            merged["bindings_schema_json"] = (
                json.dumps(template_json.get("bindings_schema"))
                if template_json.get("bindings_schema") is not None
                else ""
            )
        return _preview_template(merged)
    if is_bound:
        return _preview_bound(body)
    return _preview_inline_layer(body)
