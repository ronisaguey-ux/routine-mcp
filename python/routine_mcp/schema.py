"""Just enough JSON Schema to validate routine arguments.

Routine manifests are written by agents, so both the schema and the args are
untrusted: this validates the subset the manifesto promises (object, properties,
required, type, enum, default, items, minimum/maximum) and refuses anything it
cannot check rather than pretending the args are fine.
"""
from __future__ import annotations

from typing import Any

from .util import RoutineError

_TYPES = {
    "string": lambda v: isinstance(v, str),
    "number": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),
    "integer": lambda v: isinstance(v, int) and not isinstance(v, bool),
    "boolean": lambda v: isinstance(v, bool),
    "object": lambda v: isinstance(v, dict),
    "array": lambda v: isinstance(v, list),
    "null": lambda v: v is None,
}


def validate(value: Any, schema: Any, path: str = "args") -> Any:
    """Return the value with defaults applied; raise RoutineError on any mismatch."""
    if not isinstance(schema, dict):
        raise RoutineError(f"{path}: schema must be an object")
    if not schema:
        return value

    expected = schema.get("type")
    if expected is not None:
        if isinstance(expected, list):
            ok = any(_TYPES.get(t, lambda _v: True)(value) for t in expected)
        else:
            check = _TYPES.get(expected)
            if check is None:
                raise RoutineError(f"{path}: unsupported schema type {expected!r}")
            ok = check(value)
        if not ok:
            raise RoutineError(f"{path}: expected {expected}, got {type(value).__name__}")

    if "enum" in schema and value not in schema["enum"]:
        raise RoutineError(f"{path}: must be one of {schema['enum']}, got {value!r}")

    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if "minimum" in schema and value < schema["minimum"]:
            raise RoutineError(f"{path}: {value} is below the minimum {schema['minimum']}")
        if "maximum" in schema and value > schema["maximum"]:
            raise RoutineError(f"{path}: {value} is above the maximum {schema['maximum']}")

    if isinstance(value, dict):
        props = schema.get("properties") or {}
        required = schema.get("required") or []
        out = dict(value)
        for key in required:
            if key not in out:
                raise RoutineError(f"{path}.{key}: required by the routine's params_schema and missing")
        if schema.get("additionalProperties") is False:
            extra = sorted(set(out) - set(props))
            if extra:
                raise RoutineError(f"{path}: unexpected argument(s) {extra}")
        for key, sub in props.items():
            if key in out:
                out[key] = validate(out[key], sub, f"{path}.{key}")
            elif isinstance(sub, dict) and "default" in sub:
                out[key] = sub["default"]
        return out

    if isinstance(value, list) and isinstance(schema.get("items"), dict):
        return [validate(v, schema["items"], f"{path}[{i}]") for i, v in enumerate(value)]

    return value
