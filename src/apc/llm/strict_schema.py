"""Make tool schemas acceptable to Claude's strict tool use (grammar-constrained inputs).

Source: Claude structured outputs docs, "JSON Schema limitations" and "Schema complexity limits"
(read 2026-12-14). Not supported in strict schemas: numerical constraints (minimum, maximum,
multipleOf, exclusive*), string length constraints (minLength, maxLength), array constraints
beyond minItems 0 or 1, additionalProperties other than false, oneOf, not. Limits per request:
20 strict tools, 24 optional parameters, 16 parameters with union types.

The full original schema is still enforced by the tool gateway (jsonschema) before any tool runs,
so dropping a constraint from the wire schema never lets a bad input through; the constraint is
moved into the description so the model still sees it.
"""
from __future__ import annotations

import copy
from typing import Any

MAX_STRICT_TOOLS = 20
MAX_OPTIONAL_PARAMS = 24
MAX_UNION_PARAMS = 16
_DROP = ("minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum", "multipleOf",
         "minLength", "maxLength", "maxItems", "uniqueItems", "minProperties", "maxProperties")


def sanitize(schema: dict[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(schema)
    _walk(out)
    return out


def _walk(node: Any) -> None:
    if isinstance(node, list):
        for n in node:
            _walk(n)
        return
    if not isinstance(node, dict):
        return
    notes = [f"{k}={node.pop(k)}" for k in _DROP if k in node]
    if isinstance(node.get("minItems"), int) and node["minItems"] > 1:
        notes.append(f"minItems={node.pop('minItems')}")
    if "oneOf" in node:
        node["anyOf"] = node.pop("oneOf")
    if node.get("type") == "object" or "properties" in node:
        node["additionalProperties"] = False
    if notes:
        desc = node.get("description", "")
        node["description"] = (desc + " " if desc else "") + "(" + ", ".join(notes) + ")"
    for k, v in node.items():
        if k in ("properties", "$defs", "definitions") and isinstance(v, dict):
            for sub in v.values():
                _walk(sub)
        elif k in ("items", "anyOf", "allOf", "prefixItems"):
            _walk(v)


def _count(node: Any, acc: dict[str, int]) -> None:
    if isinstance(node, list):
        for n in node:
            _count(n, acc)
        return
    if not isinstance(node, dict):
        return
    props = node.get("properties")
    if isinstance(props, dict):
        required = set(node.get("required", []))
        for name, sub in props.items():
            if name not in required:
                acc["optional"] += 1
            if isinstance(sub, dict) and ("anyOf" in sub or isinstance(sub.get("type"), list)):
                acc["union"] += 1
            _count(sub, acc)
    for k in ("items", "anyOf", "allOf", "$defs", "definitions"):
        if k in node:
            _count(list(node[k].values()) if isinstance(node[k], dict) and k in ("$defs", "definitions") else node[k], acc)


def within_limits(schemas: list[dict[str, Any]]) -> bool:
    acc = {"optional": 0, "union": 0}
    for s in schemas:
        _count(s, acc)
    return (len(schemas) <= MAX_STRICT_TOOLS and acc["optional"] <= MAX_OPTIONAL_PARAMS
            and acc["union"] <= MAX_UNION_PARAMS)


def prepare_tools(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Strict when the whole set fits the API limits; otherwise plain tools (still gateway-validated)."""
    cleaned = [{**t, "input_schema": sanitize(t["input_schema"])} for t in tools]
    strict = within_limits([t["input_schema"] for t in cleaned])
    return [{**t, "strict": True} for t in cleaned] if strict else cleaned
