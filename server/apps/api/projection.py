"""Dict-level sparse fieldset projection for search endpoints.

Works on plain dicts (not pydantic models) — the search endpoints build
their results manually. The projection narrows top-level fields and
nested object/list fields based on ``fields[TYPE]`` selections.
"""

from __future__ import annotations

from typing import Any

from .query import SparseFieldsQuery, _parse


def project_fields(
    data: dict[str, Any],
    parsed: SparseFieldsQuery,
    top_type: str,
    field_map: dict[str, str],
    *,
    default_fields: set[str] | None = None,
) -> dict[str, Any]:
    """Narrow a plain-dict response based on ``fields[TYPE]`` selections.

    Args:
        data: the full response dict (all fields, objects not slugs).
        parsed: the parsed query model (has .fields dict).
        top_type: the TYPE name for the top-level fields (e.g. "huts").
        field_map: maps TYPE name → field name on the data dict
            (e.g. {"hut_types": "hut_type", "sources": "sources"}).
            The top_type maps to the top level (implicit).
        default_fields: fields to include when no selection is given
            (backward-compatible default). None = all fields.
    """
    fields_map = parsed.fields or {}
    if not fields_map:
        if default_fields is None:
            return data
        return {k: v for k, v in data.items() if k in default_fields}

    result = dict(data)

    # Top-level selection — the top DTO's required fields always stay
    # (sparse_include keeps them for the model-level endpoints; without
    # this, response validation fails on narrowed non-empty results,
    # e.g. fields[places]=id,parties on nearby with matches).
    top_spec = fields_map.get(top_type)
    if top_spec is not None:
        top_dto = getattr(parsed, "FIELD_TYPES", {}).get(top_type)
        declared = set(top_dto.model_fields) if top_dto is not None else set()
        # A selection may name any field the DTO declares: an optional
        # member this row happens to omit is still a valid name.
        names = set(
            _parse(top_spec, list(result.keys()) + sorted(declared - result.keys()))
        )
        names |= {
            field_name
            for field_name, info in (top_dto.model_fields.items() if top_dto else ())
            if info.is_required()
        }
        result = {k: v for k, v in result.items() if k in names}

    # Nested type selections — required fields of the nested DTO stay
    # (same rule as the top level: response validation demands them,
    # e.g. fields[parties]=slug keeps the required ``role`` too).
    for type_name, spec in fields_map.items():
        if type_name == top_type:
            continue
        field_name = field_map.get(type_name)
        if field_name is None or field_name not in result:
            continue
        value = result[field_name]
        if value is None:
            continue

        nested_dto = getattr(parsed, "FIELD_TYPES", {}).get(type_name)
        required: set[str] = set()
        declared: set[str] = set()
        if nested_dto is not None:
            declared = set(nested_dto.model_fields)
            required = {
                nested_name
                for nested_name, info in nested_dto.model_fields.items()
                if info.is_required()
            }

        if isinstance(value, list):
            result[field_name] = [
                _narrow_item(item, spec, type_name, required, declared)
                for item in value
            ]
        elif isinstance(value, dict):
            result[field_name] = _narrow_item(
                value, spec, type_name, required, declared
            )

    return result


def _narrow_item(
    item: Any,
    spec: str,
    type_name: str,
    required: set[str] | None = None,
    declared: set[str] | frozenset[str] = frozenset(),
) -> Any:
    """Narrow one nested object based on the spec."""
    if not isinstance(item, dict):
        return item
    # For wrapper dicts like {"open": {...}, "closed": {...}}, narrow
    # each inner object rather than the wrapper keys.
    if all(isinstance(v, dict) for v in item.values()) and spec != "__all__":
        return {
            key: _narrow_object(obj, spec, type_name, required, declared)
            for key, obj in item.items()
            if isinstance(obj, dict)
        }
    return _narrow_object(item, spec, type_name, required, declared)


def _narrow_object(
    obj: dict[str, Any],
    spec: str,
    type_name: str,
    required: set[str] | None = None,
    declared: set[str] | frozenset[str] = frozenset(),
) -> dict[str, Any]:
    """Narrow a flat object to the selected fields (required kept)."""
    if spec == "__all__":
        return obj
    # valid names: what this entry carries plus what its DTO declares
    available = list(obj.keys()) + sorted(set(declared) - obj.keys())
    names = set(_parse(spec, available))
    names |= required or set()
    return {k: v for k, v in obj.items() if k in names}


def field_selected(parsed: SparseFieldsQuery, top_type: str, field_name: str) -> bool:
    """Check whether ``field_name`` is in the ``fields[top_type]`` selection.

    Used to conditionally skip expensive DB work (select_related,
    annotate, prefetch_related) when a nested field isn't requested.
    No selection given = all fields (the default).
    """
    fields_map = parsed.fields or {}
    top_spec = fields_map.get(top_type)
    if top_spec is None or top_spec == "__all__":
        return True
    return field_name in {n.strip() for n in top_spec.split(",") if n.strip()}


# CI trigger
# CI trigger
# Retry CI
# trigger
# fresh PR
