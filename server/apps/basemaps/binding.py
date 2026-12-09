"""Style-template binding — ``{{layer.<key>}}`` tokens resolved server-side.

Openspec ``map-style-templates`` (design D2/D10, spec "Binding tokens and
resolution"). A template document
(:class:`server.apps.basemaps.models.MapStyleTemplate`) is a complete
MapLibre style whose per-layer facts are ``{{layer.<key>}}`` tokens;
:func:`bind_style` turns it into the plain document of ONE layer row:

* **Whole-node** tokens (a string that is exactly ``{{layer.key}}``) take
  any JSON value — a scalar or a whole subtree (an expression, a filter).
* **Inline** occurrences inside longer strings and **object keys** take
  scalars only; booleans render ``true``/``false`` and integral numbers
  without a trailing ``.0``.
* ``None`` (a ``null`` binding, a ``NULL`` column) removes the node — the
  property or the array element; inline or in a key it is an error.
* A ``json`` binding's subtree is inserted as-is and never resolved
  again (parameter and environment tokens inside it are resolved by the
  serving pipeline afterwards); it is only scanned to REJECT a binding
  token it may carry.
* ``//``-prefixed editor comment keys pass through untouched and are not
  scanned (copied, never aliased).
* Two object keys that collide after substitution are an error, as is a
  token the values do not provide (leftover) and a ``{{layer.…}}``-shaped
  string that is not a well-formed token.
* A binding VALUE that carries a binding token is an error — a whole-node
  string, or any string inside a ``json`` subtree: values are inserted
  as-is and never resolve tokens, so such a token would reach the served
  document verbatim (the spec: no ``{{layer.…}}`` token is ever served).
  The save and seed gates reject it; the serve-time guard is the net
  beneath.

Values come from :func:`effective_values`: the row's built-ins (``slug``,
``min_zoom``, ``max_zoom``) ∪ the template's schema defaults ∪ the row's
``style_bindings`` — keys the schema does not declare are ignored at bind
time (they are rejected by ``MapLayer.clean()`` and the seed gate). Every
failure is a :class:`BindingError` subclass naming the key and the path.

The module is pure (no Django, no database): the seed, the dump, the
admin preview and serve-time all share this one binder. One exception
on purpose — :func:`materialize_bound_layers`, the rollback data step
that migration 0019's reverse and the ``map_templates_materialize``
command share: it writes through whatever model classes it is handed
(historical or live) and imports nothing from Django itself.

It also defines the seed's content FINGERPRINTS (:func:`content_digest`,
:func:`row_seeded_content`, :func:`template_seeded_content`) — one
definition for ``map_seed`` and the derived ``seed_state()`` of the two
models, so the two can never disagree. Fingerprints and seed
comparisons run over :func:`normalized_json`, the canonical form with
integral floats read as integers: the admin editor's JSON round-trip
turns every ``5.0`` into ``5``, and a document that differs from the
seed in number form only is the seed's document, not an edit.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final, Literal

from .validation import (
    BINDING_KEY_RE,
    BINDING_TOKEN_INLINE_RE,
    BINDING_TOKEN_RE,
    MALFORMED_BINDING_TOKEN_RE,
)

if TYPE_CHECKING:
    from .models import MapLayer, MapStyleTemplate

#: Code-level revision of the binder's SEMANTICS — a content input of every
#: cache key and ``?v=`` token derived from a bound document (the
#: ``STYLE_COMPOSITION_REVISION`` pattern in api.py): bump it whenever the
#: output of :func:`bind_style` for the same inputs can change.
BINDING_REVISION: int = 1

#: Built-in binding keys — read from the layer row, never declared in a
#: schema and never bound.
BUILTIN_BINDING_KEYS: frozenset[str] = frozenset({"slug", "min_zoom", "max_zoom"})

#: Allowed ``type`` values of a ``bindings_schema`` entry.
BINDING_TYPES: frozenset[str] = frozenset(
    {"string", "number", "integer", "boolean", "json"}
)

#: The numeric types — the ones ``min``/``max`` apply to.
NUMERIC_BINDING_TYPES: frozenset[str] = frozenset({"number", "integer"})

#: Allowed keys of one ``bindings_schema`` entry (typo safety).
BINDING_SCHEMA_ENTRY_KEYS: frozenset[str] = frozenset(
    {"type", "default", "min", "max", "description"}
)

#: Reserved parameter-slug prefix (``MapParameter.clean()``): parameter
#: tokens and binding tokens share the ``{{…}}`` syntax, so no parameter
#: may be called ``layer.<anything>``.
LAYER_BINDING_PREFIX: str = "layer."

#: Attribute the per-instance memo of :func:`template_document_digest` lives
#: under on the template instance. Dropped whenever the document can
#: change: assigning ``MapStyleTemplate.document``, saving or reloading the
#: row (the model hooks it). An IN-PLACE edit of the same document object
#: is invisible until the row is saved — as it is to any ``JSONField``.
TEMPLATE_DIGEST_MEMO: Final[str] = "_document_digest_memo"

#: Sentinel for a node removed by a ``null`` binding (never a JSON value).
_REMOVED: Final[object] = object()

_SCALARS: Final[tuple[type, ...]] = (str, bool, int, float)


# ── Errors ──────────────────────────────────────────────────────────────


class BindingError(ValueError):
    """Base class: a template document cannot be bound for a row.

    ``key`` is the binding key involved (``None`` for structural errors
    such as key collisions), ``path`` the JSON path of the offending node
    in the template (``$.sources.wd-{{layer.slug}}.tiles[0]``). The
    serve-time guard treats every subclass alike (design D9): the layer
    is unservable and one warning names the layer and the reason.
    """

    def __init__(self, message: str, *, key: str | None = None, path: str = "") -> None:
        super().__init__(message)
        self.key = key
        self.path = path


class MissingBindingError(BindingError):
    """A token the values do not provide — a required key the row does not
    bind, or a key the schema does not declare."""


class MalformedBindingTokenError(BindingError):
    """A ``{{layer.…}}``-shaped string that is not a well-formed token."""


class NullBindingError(BindingError):
    """A ``null`` binding used inline or in an object key (``null`` only
    removes a whole node)."""


class NonScalarBindingError(BindingError):
    """An object or array binding used inline or in an object key."""


class KeyCollisionError(BindingError):
    """Two object keys are equal after substitution."""


class BindingSchemaError(BindingError):
    """A ``bindings_schema`` is malformed, or a row's bindings violate it
    (raised by :func:`validate_bindings`)."""


class BindingTokenInValueError(BindingError):
    """A binding value carries a binding token — values are inserted as-is
    and never resolve tokens, so the token would reach the served document
    verbatim. Raised for a whole-node string, a string used inline or in a
    key, and any string inside a ``json`` subtree; also for a token that
    the substitution ASSEMBLED from fragments (reported at the node's own
    path)."""


# ── Token scan ──────────────────────────────────────────────────────────


def _iter_strings_and_keys(node: Any) -> Iterator[str]:
    """Yield every string node and every object key, skipping ``//``
    comment subtrees (they are never scanned)."""
    if isinstance(node, str):
        yield node
    elif isinstance(node, dict):
        for key, child in node.items():
            if isinstance(key, str) and key.startswith("//"):
                continue
            yield key
            yield from _iter_strings_and_keys(child)
    elif isinstance(node, (list, tuple)):
        for child in node:
            yield from _iter_strings_and_keys(child)


def binding_tokens(document: Any) -> set[str]:
    """Keys of every well-formed ``{{layer.<key>}}`` token in ``document``.

    Whole-node, inline and in object keys; editor comments skipped (the
    walker never enters a ``//`` key — the same keys
    ``strip_style_comments`` drops, without copying the document first).
    Built-ins are included (``{{layer.slug}}`` → ``slug``). Malformed
    look-alikes are not tokens — :func:`bind_style` rejects them.
    """
    text = "\n".join(_iter_strings_and_keys(document))
    if not text:
        return set()
    return set(BINDING_TOKEN_INLINE_RE.findall(text))


# ── The binder ──────────────────────────────────────────────────────────


def bind_style(document: Any, values: dict[str, Any]) -> dict[str, Any]:
    """Bind a template document to one row's values — pure, never mutates.

    ``values`` maps binding keys (built-ins and schema-declared keys) to
    JSON values; a key that is absent is a
    :class:`MissingBindingError`, a key mapped to ``None`` removes its
    node. See the module docstring for the substitution rules. The
    result never aliases ``document`` or ``values``.
    """
    if not isinstance(document, dict):
        raise BindingError("the template document must be a JSON object", path="$")
    bound = _bind(document, values, "$")
    if not isinstance(bound, dict):  # pragma: no cover — _bind preserves types
        raise BindingError("the template document must be a JSON object", path="$")
    return bound


def _bind(node: Any, values: dict[str, Any], path: str) -> Any:
    if isinstance(node, str):
        return _bind_string(node, values, path)
    if isinstance(node, list):
        bound_list: list[Any] = []
        for index, child in enumerate(node):
            bound_child = _bind(child, values, f"{path}[{index}]")
            if bound_child is not _REMOVED:
                bound_list.append(bound_child)
        return bound_list
    if isinstance(node, dict):
        bound_dict: dict[str, Any] = {}
        for key, child in node.items():
            if isinstance(key, str) and key.startswith("//"):
                # Editor comment: passes through as authored, unscanned —
                # copied like every other node (the result never aliases
                # the template).
                bound_dict[key] = copy_document(child)
                continue
            bound_key = _bind_key(key, values, f"{path}.{key}")
            bound_child = _bind(child, values, f"{path}.{key}")
            if bound_child is _REMOVED:
                continue
            if bound_key in bound_dict:
                raise KeyCollisionError(
                    f"key collision at {path}: {bound_key!r} is produced by "
                    "more than one key after binding",
                    path=f"{path}.{key}",
                )
            bound_dict[bound_key] = bound_child
        return bound_dict
    return node


def _may_carry_token(text: str) -> bool:
    """Whether ``text`` holds anything ``{{layer.…}}``-shaped — a token or
    a malformed look-alike (``{{ layer.x }}``: stray whitespace). The
    cheap substring test first; only a string naming ``layer.`` pays the
    regex. A plain ``"{{layer."`` test let the whitespace look-alikes
    through unbound and unreported (review nit)."""
    return "layer." in text and MALFORMED_BINDING_TOKEN_RE.search(text) is not None


def _bind_string(node: str, values: dict[str, Any], path: str) -> Any:
    match = BINDING_TOKEN_RE.fullmatch(node)
    if match is not None:
        return _whole_node(match.group(1), values, path)
    if not _may_carry_token(node):
        return node
    bound = BINDING_TOKEN_INLINE_RE.sub(
        lambda m: _inline(m.group(1), values, path), node
    )
    _reject_malformed(bound, path)
    return bound


def _bind_key(key: str, values: dict[str, Any], path: str) -> str:
    """Object keys always take the inline (scalar) rendering — a key that
    is exactly a token cannot become a subtree. ``path`` is the key's own
    path (``$.sources.wd-{{layer.Foo}}``), so an error names the key."""
    if not _may_carry_token(key):
        return key
    bound = BINDING_TOKEN_INLINE_RE.sub(
        lambda m: _inline(m.group(1), values, path), key
    )
    _reject_malformed(bound, path)
    return bound


def _reject_malformed(text: str, path: str) -> None:
    """After substitution every token of the template is gone. What still
    looks like one is an authoring error either way: a WELL-FORMED token
    was assembled by the substitution (a value carried a fragment —
    values carrying a whole token are rejected earlier) and is reported as
    the binding token it is; anything else was malformed from the start."""
    match = BINDING_TOKEN_INLINE_RE.search(text)
    if match is not None:
        raise BindingTokenInValueError(
            f"binding token {{{{layer.{match.group(1)}}}}} appears in the bound "
            f"text at {path} — it was produced by the substitution, not "
            "authored there: a binding value must not carry a binding token",
            key=match.group(1),
            path=path,
        )
    match = MALFORMED_BINDING_TOKEN_RE.search(text)
    if match is not None:
        snippet = text[match.start() : match.start() + 40]
        raise MalformedBindingTokenError(
            f"malformed binding token at {path}: {snippet!r} — expected "
            "{{layer.<key>}} with key [a-z0-9_]+",
            path=path,
        )


def _token_snippet(text: str) -> str:
    """``text`` around its first ``{{layer.`` (or look-alike), short enough
    for a message."""
    match = MALFORMED_BINDING_TOKEN_RE.search(text)
    start = max((match.start() if match is not None else 0) - 12, 0)
    return text[start : start + 52]


def _token_in_value(value: Any) -> str | None:
    """The first string inside a binding value that carries ``{{layer.``
    or a look-alike (``{{ layer.``) — the value itself (a string), or any
    string or key inside a ``json`` subtree; ``//`` comment subtrees are
    not scanned. ``None`` when the value is clean."""
    if isinstance(value, str):
        return value if _may_carry_token(value) else None
    if isinstance(value, dict):
        for key, child in value.items():
            if isinstance(key, str) and key.startswith("//"):
                continue
            found = _token_in_value(key)
            if found is None:
                found = _token_in_value(child)
            if found is not None:
                return found
        return None
    if isinstance(value, (list, tuple)):
        for child in value:
            found = _token_in_value(child)
            if found is not None:
                return found
    return None


def _reject_token_in_value(key: str, value: Any, path: str) -> None:
    """A binding value may not carry a binding token (see
    :class:`BindingTokenInValueError`) — checked wherever a value is
    used, whole-node, inline or in a key."""
    offending = _token_in_value(value)
    if offending is not None:
        raise BindingTokenInValueError(
            f"binding value of {{{{layer.{key}}}}} at {path} carries a binding "
            f"token ({_token_snippet(offending)!r}) — binding values are "
            "inserted as-is and never resolve tokens; take the value from the "
            "row or put the token in the template",
            key=key,
            path=path,
        )


def _missing(key: str, path: str) -> MissingBindingError:
    return MissingBindingError(
        f"binding {{{{layer.{key}}}}} at {path} has no value — the row does "
        "not bind a required key, or the template does not declare it",
        key=key,
        path=path,
    )


def _whole_node(key: str, values: dict[str, Any], path: str) -> Any:
    if key not in values:
        raise _missing(key, path)
    value = values[key]
    if value is None:
        return _REMOVED
    if isinstance(value, bool):
        return value
    if isinstance(value, float):
        # Integral floats normalize to integers (MapLayer.min_zoom is a
        # FloatField): ``minzoom: 5``, never ``5.0``.
        return int(value) if value.is_integer() else value
    _reject_token_in_value(key, value, path)
    if isinstance(value, (dict, list, tuple)):
        # Inserted as-is — not resolved again — as a JSON-shaped copy that
        # never aliases the input (a tuple a caller passed in Python
        # becomes the array it is in JSON).
        return _json_copy(value)
    return value


def _json_copy(value: Any) -> Any:
    """Structural JSON copy of a binding value: tuples become lists at
    every depth, dicts and scalars are preserved."""
    if isinstance(value, dict):
        return {key: _json_copy(child) for key, child in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_copy(child) for child in value]
    return value


def _inline(key: str, values: dict[str, Any], path: str) -> str:
    if key not in values:
        raise _missing(key, path)
    return _format_inline(values[key], key, path)


def _format_inline(value: Any, key: str, path: str) -> str:
    if value is None:
        raise NullBindingError(
            f"binding {{{{layer.{key}}}}} is null at {path} — null removes a "
            "whole node and cannot be used inline or in a key",
            key=key,
            path=path,
        )
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return str(int(value)) if value.is_integer() else str(value)
    if isinstance(value, str):
        _reject_token_in_value(key, value, path)
        return value
    raise NonScalarBindingError(
        f"binding {{{{layer.{key}}}}} at {path} must be a scalar inline or in "
        f"a key, got {type(value).__name__}",
        key=key,
        path=path,
    )


# ── Values: built-ins ∪ schema defaults ∪ bindings ──────────────────────


def builtin_binding_values(
    slug: str, min_zoom: float | None, max_zoom: float | None
) -> dict[str, Any]:
    """The row-derived built-ins. A ``NULL`` column is a ``None`` value
    (removes a whole node; an error inline or in a key)."""
    return {"slug": slug, "min_zoom": min_zoom, "max_zoom": max_zoom}


def declared_binding_keys(schema: Mapping[str, Any] | None) -> frozenset[str]:
    """Keys of the schema entries that are usable (an object entry)."""
    if not isinstance(schema, dict):
        return frozenset()
    return frozenset(key for key, entry in schema.items() if isinstance(entry, dict))


def effective_values(
    schema: Mapping[str, Any] | None,
    bindings: Mapping[str, Any] | None,
    builtins: Mapping[str, Any],
) -> dict[str, Any]:
    """One row's binding values: built-ins ∪ schema defaults ∪ bindings.

    ``bindings`` wins over the schema ``default``; keys the schema does
    not declare are IGNORED (rejected by ``clean()`` and the seed gate,
    never at bind time); built-ins can be neither declared nor bound —
    a binding OR a schema default stored under a built-in name is
    ignored as well (such a schema is rejected by
    :func:`schema_errors`; the row's value always wins). The result is
    taken AFTER defaults, so a changed default changes it (and every
    digest derived from it) exactly like a changed binding.
    """
    declared = declared_binding_keys(schema)
    values: dict[str, Any] = dict(builtins)
    for key in declared:
        if key in BUILTIN_BINDING_KEYS:
            # never a default source: built-ins come from the row (a
            # schema declaring one is rejected; consistency with the
            # binding loop below, which skips them too)
            continue
        entry = schema[key] if isinstance(schema, dict) else {}
        if "default" in entry:
            values[key] = entry["default"]
    if isinstance(bindings, dict):
        for key, value in bindings.items():
            if key in BUILTIN_BINDING_KEYS or key not in declared:
                continue
            values[key] = value
    return values


def effective_binding_values(layer: MapLayer) -> dict[str, Any]:
    """:func:`effective_values` for a layer row and its STORED template.

    Built-ins come from the row's columns, defaults from the template's
    ``bindings_schema``, then the row's ``style_bindings`` (undeclared
    keys ignored). An unbound row yields only its built-ins.
    """
    template = layer.style_template
    if template is None:
        return builtin_binding_values(layer.slug, layer.min_zoom, layer.max_zoom)
    return effective_values(
        template.bindings_schema,
        layer.style_bindings,
        builtin_binding_values(layer.slug, layer.min_zoom, layer.max_zoom),
    )


# ── Digests (memo keys, seed fingerprints) ──────────────────────────────


def canonical_json(value: Any) -> str:
    """Deterministic JSON text: sorted keys, compact separators — STRICT
    about number types (``5`` and ``5.0`` stay distinct).

    The parity fixtures are compared in this form (``5`` ≠ ``5.0`` is a
    difference there); the seed fingerprints use :func:`normalized_json`
    on top of it.
    """
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _normalize_numbers(value: Any) -> Any:
    """``value`` with every integral float turned into an integer, at any
    depth (``5.0`` → ``5``); every other type — ``bool`` included — is
    left as it is."""
    if isinstance(value, float):
        return int(value) if value.is_integer() else value
    if isinstance(value, dict):
        return {key: _normalize_numbers(child) for key, child in value.items()}
    if isinstance(value, (list, tuple)):
        return [_normalize_numbers(child) for child in value]
    return value


def normalized_json(value: Any) -> str:
    """:func:`canonical_json` of ``value`` with every integral float read
    as an integer — the form the seed's fingerprints and comparisons
    run over (review round 3, B1).

    The admin editor's JSON round-trip turns ``5.0`` into ``5`` (a
    JavaScript number has no integer form to keep), so a stored document
    that differs from the seed in number FORM only is the seed's
    document: it hashes to the seed's digest and compares equal to the
    seed's definition. Everything else stays as strict as
    :func:`canonical_json` — ``true`` ≠ ``1``, ``5`` ≠ ``5.5``, key
    order never matters.
    """
    return canonical_json(_normalize_numbers(value))


def content_digest(value: Any) -> str:
    """Short content digest: SHA-256 over :func:`normalized_json`, 16 hex
    chars (collision-free at catalog scale, short enough for cache keys
    and ``?v=`` tokens).

    The seed's ownership fingerprint: a row still "hashes to the
    recorded digest" after an admin save that only changed number forms
    — so it reads as *seeded*, not *customized*. Integral floats and
    integers are therefore one content here, where the parity
    comparison (:func:`canonical_json`) keeps them apart.
    """
    return hashlib.sha256(normalized_json(value).encode("utf-8")).hexdigest()[:16]


def binding_values_digest(layer: MapLayer) -> str:
    """Digest of the row's effective binding values (after defaults) —
    a memo and token input that moves with any binding, schema default
    or built-in change."""
    return content_digest(effective_binding_values(layer))


def template_document_digest(template: MapStyleTemplate) -> str:
    """Digest of the template's content — the template is keyed by content
    rather than ``modified`` wherever a cache depends on it.

    Memoized on the template instance: a bound row's document, token,
    cache key and ETag input all digest the same template, ≈ 8 times per
    row per uncached catalog render. The memo is dropped when ``document``
    is assigned, and when the row is saved or reloaded
    (:func:`invalidate_template_digest`); a document edited in place must
    be saved before a row bound to that same instance re-reads it.
    """
    memo: str | None = getattr(template, TEMPLATE_DIGEST_MEMO, None)
    if memo is None:
        memo = content_digest(template.document)
        setattr(template, TEMPLATE_DIGEST_MEMO, memo)
    return memo


def invalidate_template_digest(template: MapStyleTemplate) -> None:
    """Drop :func:`template_document_digest`'s memo on ``template`` — after
    its document was assigned, the row was saved or reloaded."""
    vars(template).pop(TEMPLATE_DIGEST_MEMO, None)


def template_seeded_content(document: Any, bindings_schema: Any) -> dict[str, Any]:
    """The content a template row's ``seed_digest`` fingerprints:
    ``{"document": …, "bindings_schema": …}``.

    The schema is part of it: a schema-only admin edit (a default, a
    range) changes what the bound rows serve as much as a document edit
    does, so it makes the row *customized* (reported, left untouched by
    the seed) instead of being silently reverted. ONE definition for
    ``map_seed`` (the seed's definition) and ``MapStyleTemplate.seed_state()``
    (the stored row), so the two can never disagree.
    """
    return {"document": document, "bindings_schema": bindings_schema}


def bound_document_cache_key(layer: MapLayer) -> str:
    """Memo key of a bound document: template pk, template document
    digest, effective binding values digest, binder revision. Two rows
    with equal inputs share one entry (the document is a pure function
    of them); any input change reaches a different key. Raises
    :class:`BindingError` for a row that binds no template.
    """
    template = layer.style_template
    if template is None:
        raise BindingError(f"layer {layer.slug!r} binds no style template")
    return (
        f"basemaps:bound:{template.pk}:{template_document_digest(template)}:"
        f"{binding_values_digest(layer)}:{BINDING_REVISION}"
    )


def seeded_style_content(
    style: Any, bindings: Any, template: tuple[str, str] | None
) -> dict[str, Any]:
    """The content a layer row's ``seed_digest`` fingerprints:
    ``{"style": <inline style or null>, "bindings": <style_bindings or
    null>, "template": [slug, profile] | null}``.

    ONE definition for ``map_seed`` (over the content it is about to
    write) and :func:`row_seeded_content` (over the stored row), so the
    two can never disagree. An empty bindings object reads as null (the
    seed's own convention). The template IDENTITY is part of the content
    (review round 3, S4): a row is seeded as "bound to THIS template
    with these bindings", so a curator re-binding it to another template
    is an edit like any other (the digest no longer matches — customized,
    left untouched), while a row untouched since the last seed follows a
    seed-side change of template and is re-bound (design D7).
    """
    return {
        "style": style if isinstance(style, dict) else None,
        "bindings": bindings if bindings else None,
        "template": [template[0], template[1]] if template is not None else None,
    }


def row_seeded_content(layer: MapLayer) -> dict[str, Any]:
    """The layer row's seeded style content — what its ``seed_digest``
    fingerprints (:func:`seeded_style_content` over the stored row):
    ``{"style": <inline style or null>, "bindings": <style_bindings or
    null>, "template": [slug, profile] | null}``."""
    template = layer.style_template
    key = (template.slug, template.profile) if template is not None else None
    return seeded_style_content(layer.style, layer.style_bindings, key)


# ── Schema ──────────────────────────────────────────────────────────────


def _type_problem(value: Any, kind: str) -> str | None:
    """``None`` when ``value`` is a valid non-null ``kind`` value, else a
    short description of the problem (the caller names the key)."""
    if kind == "string":
        if not isinstance(value, str):
            return f"expected string, got {type(value).__name__}"
        return None
    if kind == "number":
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return f"expected number, got {type(value).__name__}"
        return None
    if kind == "integer":
        if not _is_integer(value):
            return f"expected an integer, got {type(value).__name__}"
        return None
    if kind == "boolean":
        if not isinstance(value, bool):
            return f"expected boolean, got {type(value).__name__}"
        return None
    if kind == "json":
        if not isinstance(value, _SCALARS + (dict, list)):
            return f"expected a JSON value, got {type(value).__name__}"
        return None
    return None  # unknown type: the schema's own error


def _is_number(value: Any) -> bool:
    return not isinstance(value, bool) and isinstance(value, (int, float))


def _is_integer(value: Any) -> bool:
    """An ``integer`` binding value: an ``int`` — ``bool`` excluded, it is
    an ``int`` subclass and ``true`` is not a zoom — or an integral float
    (``12.0``: the JSON number the editor's round-trip stores as ``12``
    anyway, and the one :func:`normalized_json` reads as ``12``). A
    fractional value (``12.5``) is not one: the tile URL would carry it
    into a parameter the tile function casts ``::int`` — every tile of
    the overlay would fail."""
    if isinstance(value, bool):
        return False
    return isinstance(value, int) or (isinstance(value, float) and value.is_integer())


def schema_errors(schema: Any) -> list[str]:
    """Shape of a ``bindings_schema``: an object of ``{key: {type, default?,
    min?, max?, description?}}`` — key grammar ``[a-z0-9_]+``, no built-in
    declared, a known ``type``, ``min``/``max`` on the numeric types only
    (``number``, ``integer``), a default of the declared type (``null`` is
    type-less), no unknown entry keys. Messages name the key; ``[]`` when
    valid (``None`` is valid).
    """
    if schema is None:
        return []
    if not isinstance(schema, dict):
        return ["bindings_schema must be a JSON object"]
    errors: list[str] = []
    for key in sorted(schema):
        entry = schema[key]
        if key in BUILTIN_BINDING_KEYS:
            errors.append(
                f"{key}: reserved built-in — {{{{layer.{key}}}}} comes from the "
                "row and cannot be declared"
            )
            continue
        if not isinstance(key, str) or BINDING_KEY_RE.fullmatch(key) is None:
            errors.append(f"{key!r}: binding keys use [a-z0-9_]+ (snake_case)")
            continue
        if not isinstance(entry, dict):
            errors.append(f"{key}: the schema entry must be an object")
            continue
        unknown = sorted(set(entry) - BINDING_SCHEMA_ENTRY_KEYS)
        if unknown:
            errors.append(
                f"{key}: unknown schema key(s) {', '.join(unknown)} (allowed: "
                f"{', '.join(sorted(BINDING_SCHEMA_ENTRY_KEYS))})"
            )
        kind = entry.get("type")
        if kind not in BINDING_TYPES:
            errors.append(
                f"{key}: type must be one of {', '.join(sorted(BINDING_TYPES))}, "
                f"got {kind!r}"
            )
        for bound in ("min", "max"):
            if bound in entry and kind not in NUMERIC_BINDING_TYPES:
                errors.append(f"{key}: {bound} applies to type number or integer only")
            elif bound in entry and not _is_number(entry[bound]):
                errors.append(f"{key}: {bound} must be a number")
        if "description" in entry and not isinstance(entry["description"], str):
            errors.append(f"{key}: description must be a string")
        if (
            "default" in entry
            and entry["default"] is not None
            and kind in BINDING_TYPES
        ):
            problem = _type_problem(entry["default"], kind)
            if problem is not None:
                errors.append(f"{key}: default is invalid — {problem}")
    return errors


def _value_errors(key: str, value: Any, entry: Mapping[str, Any]) -> list[str]:
    """One bound value against its schema entry (messages name the key)."""
    if value is None:
        if "default" in entry and entry["default"] is None:
            return []
        return [f"{key}: null is only valid where the schema default is null"]
    kind = entry.get("type")
    if kind not in BINDING_TYPES:
        return []  # the schema's own error (schema_errors names it)
    problem = _type_problem(value, kind)
    if problem is not None:
        return [f"{key}: {problem}"]
    if kind in NUMERIC_BINDING_TYPES:
        low, high = entry.get("min"), entry.get("max")
        if (_is_number(low) and value < low) or (_is_number(high) and value > high):
            low_text = low if _is_number(low) else "-∞"
            high_text = high if _is_number(high) else "∞"
            return [
                f"{key}: {value} is outside the allowed range {low_text}–{high_text}"
            ]
    return []


def binding_schema_errors(
    schema: Mapping[str, Any] | None,
    bindings: Any,
    *,
    ignore_keys: Iterable[str] = (),
) -> list[str]:
    """A row's ``style_bindings`` against a template's schema.

    Empty list when valid; otherwise one message per problem, each naming
    the key: an object is required; undeclared keys are rejected (keys in
    ``ignore_keys`` — stale keys a template rename prunes — are skipped);
    every key declared WITHOUT a default must be bound ("required");
    values must have the declared type and lie within ``min``/``max``
    (the numeric types only); ``null`` is valid only where the default is
    null.
    """
    stored: dict[str, Any] = {}
    if isinstance(bindings, dict):
        stored = bindings
    elif bindings is not None:
        return ["bindings must be a JSON object"]
    declared = declared_binding_keys(schema)
    schema_map = schema if isinstance(schema, dict) else {}
    ignored = set(ignore_keys)
    errors: list[str] = []
    for key in sorted(stored):
        if key in ignored:
            continue
        if key in BUILTIN_BINDING_KEYS:
            errors.append(f"{key}: built-ins come from the row and cannot be bound")
            continue
        if key not in declared:
            errors.append(f"{key}: not declared by the template's bindings_schema")
            continue
        entry = schema_map[key]
        if isinstance(entry, dict):
            errors.extend(_value_errors(key, stored[key], entry))
    for key in sorted(declared):
        entry = schema_map[key]
        if not isinstance(entry, dict):
            continue
        if key not in stored and "default" not in entry:
            errors.append(f"{key}: required binding missing (no default)")
    return errors


def validate_bindings(
    schema: Mapping[str, Any] | None,
    bindings: Any,
    *,
    ignore_keys: Iterable[str] = (),
) -> None:
    """:func:`binding_schema_errors` as an exception — raises
    :class:`BindingSchemaError` naming every offending key."""
    errors = binding_schema_errors(schema, bindings, ignore_keys=ignore_keys)
    if errors:
        raise BindingSchemaError("; ".join(errors))


def copy_document(node: Any) -> Any:
    """Structural copy of a JSON tree (dicts, lists, scalars).

    ≈ 2× faster than :func:`copy.deepcopy` on a style document (no memo
    dict, no type dispatch) — used to hand out copies of a memoized bound
    document, never the memoized object itself.
    """
    if isinstance(node, dict):
        return {key: copy_document(child) for key, child in node.items()}
    if isinstance(node, list):
        return [copy_document(child) for child in node]
    return node


# ── Rollback data step (migration 0019's reverse + the command) ──────────


@dataclass(frozen=True)
class MaterializedRow:
    """One bound row's outcome of :func:`materialize_bound_layers`."""

    slug: str
    spec: str
    profile: str
    #: ``"<template slug> [<profile>]"`` the row was bound to.
    template: str
    #: The binder error that stopped the row — it was left UNTOUCHED
    #: (still bound); ``None`` on success.
    error: str | None
    #: What the row's fingerprint means for a ROLL-FORWARD (the next seed
    #: run of this image) — read BEFORE the row changed, so it holds for
    #: a row that was left bound too:
    #:
    #: * ``"matching"`` — the fingerprint still described the bound
    #:   content and now describes the inline document the row received:
    #:   the row reads as untouched since the last seed and is bound again;
    #: * ``"none"`` — the row carried no fingerprint (never seeded by this
    #:   image, or seeded before the fingerprints existed) and still carries
    #:   none: the roll-forward CLAIMS it like a first run — binds it again,
    #:   and merely reports a row that differs from the reference fixture
    #:   (design D7) — it never reads as detached;
    #: * ``"stale"`` — customized before the rollback: the digest no longer
    #:   described the bound content and is kept as it was, so the next run
    #:   reads the row as DETACHED and leaves it inline (``--force-styles``
    #:   re-attaches it).
    fingerprint: Literal["matching", "none", "stale"]


def _fingerprint_state(layer: Any) -> Literal["matching", "none", "stale"]:
    """``MaterializedRow.fingerprint`` of a bound row as it is stored."""
    if not layer.seed_digest:
        return "none"
    return (
        "matching"
        if content_digest(row_seeded_content(layer)) == layer.seed_digest
        else "stale"
    )


def materialize_bound_layers(layer_model: Any) -> list[MaterializedRow]:
    """Rewrite every template-bound row as an INLINE row (rollback step 1).

    Schema-neutral rollback of openspec map-style-templates (design D8):
    each bound row gets its bound document as ``style``, the template's
    ``version`` and ``styl_ignored_rules``, and loses ``style_template``
    and ``style_bindings`` — so both the three-way constraint and the
    previous ``style_xor_style_url`` hold. ``layer_model`` is the layer
    model class — the LIVE ``MapLayer`` (the
    ``map_templates_materialize`` command) or the HISTORICAL one
    (``apps.get_model`` in migration 0019's reverse); only its fields and
    ``save()`` are used. Idempotent: a second call finds no bound row.

    The seed fingerprint FOLLOWS the content (review round 3, S3): a row
    that still hashed to its recorded digest as a bound row gets the
    digest of the inline content it receives — :func:`row_seeded_content`
    of the written row — so a roll-forward (this image again, the seed
    definition bound) reads it as *untouched since the last seed* and
    binds it again like the converting run of design D7, instead of
    mistaking every row for a detached one. A row that did NOT hash to
    its digest was customized before the rollback: it keeps that stale
    fingerprint on purpose (the digest mismatch is what keeps a
    customized, now inline row from being re-bound behind the owner's
    back — ``--force-styles`` reclaims it). A row that carried no
    fingerprint keeps none: the roll-forward claims it like a first run
    (design D7). The previous image's ``map_seed`` (rollback step 3)
    rewrites every style without touching the digest, which is why a
    roll-forward AFTER that step needs ``--force-styles`` for every row
    (design D8).

    One entry per bound row, in pk order, each with what its fingerprint
    means for the roll-forward (:class:`MaterializedRow`). A row whose
    document cannot be bound is reported (``error``) and left untouched
    — the migration aborts on any failure, the command materializes the
    rest and exits nonzero. ``modified`` moves with the write (the row's
    trigger): the style source kind changed, so the row's tokens rotate.
    """
    rows: list[MaterializedRow] = []
    bound = layer_model.objects.filter(style_template__isnull=False).order_by("pk")
    for layer in bound.select_related("style_template"):
        template = layer.style_template
        identity = (layer.slug, layer.spec, layer.profile)
        template_label = f"{template.slug} [{template.profile}]"
        # read BEFORE the row changes: what does the recorded digest say?
        fingerprint = _fingerprint_state(layer)
        values = effective_values(
            template.bindings_schema,
            layer.style_bindings,
            builtin_binding_values(layer.slug, layer.min_zoom, layer.max_zoom),
        )
        try:
            document = bind_style(template.document, values)
        except BindingError as exc:
            rows.append(
                MaterializedRow(*identity, template_label, str(exc), fingerprint)
            )
            continue
        layer.style = document
        layer.version = template.version
        layer.styl_ignored_rules = template.styl_ignored_rules
        layer.style_template = None
        layer.style_bindings = None
        update_fields = [
            "style",
            "version",
            "styl_ignored_rules",
            "style_template",
            "style_bindings",
        ]
        if fingerprint == "matching":
            # the fingerprint of the row as it is NOW (inline, no template)
            layer.seed_digest = content_digest(row_seeded_content(layer))
            update_fields.append("seed_digest")
        layer.save(update_fields=update_fields)
        rows.append(MaterializedRow(*identity, template_label, None, fingerprint))
    return rows
