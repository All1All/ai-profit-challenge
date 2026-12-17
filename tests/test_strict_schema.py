"""Tool schemas sent to Claude must not use JSON Schema features strict mode rejects (staging 400, 2026-12-14)."""
from __future__ import annotations

import json

from apc.engines.skills import CapabilityEvaluator
from apc.llm.strict_schema import MAX_STRICT_TOOLS, prepare_tools, sanitize, within_limits
from apc.engines import all_tools

FORBIDDEN = ("minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum", "multipleOf", "minLength",
             "maxLength", "maxItems", "oneOf", "not")


def _keys(node, found):
    if isinstance(node, dict):
        for k, v in node.items():
            if k in FORBIDDEN and not isinstance(v, dict):
                found.add(k)
            if k == "minItems" and isinstance(v, int) and v > 1:
                found.add("minItems>1")
            if k == "additionalProperties" and v is not False:
                found.add("additionalProperties")
            _keys(v, found)
    elif isinstance(node, list):
        for n in node:
            _keys(n, found)


def test_every_builtin_tool_schema_is_strict_compatible_after_sanitizing():
    for spec in all_tools(CapabilityEvaluator(None)):
        found: set[str] = set()
        _keys(sanitize(spec.input_schema), found)
        assert not found, f"{spec.name}: {found}"


def test_constraint_moves_to_description_and_original_is_untouched():
    original = {"type": "object", "properties": {"n": {"type": "integer", "minimum": 1, "maximum": 5}},
                "required": ["n"]}
    s = sanitize(original)
    assert "minimum" not in s["properties"]["n"] and "minimum=1" in s["properties"]["n"]["description"]
    assert s["additionalProperties"] is False
    assert original["properties"]["n"]["maximum"] == 5


def test_too_many_tools_are_sent_without_strict():
    tools = [{"name": f"t{i}", "description": "d", "input_schema": {"type": "object", "properties": {}}}
             for i in range(MAX_STRICT_TOOLS + 1)]
    assert all("strict" not in t for t in prepare_tools(tools))
    assert all(t["strict"] for t in prepare_tools(tools[:3]))


def test_optional_parameter_limit_is_counted():
    many = {"type": "object", "properties": {f"p{i}": {"type": "string"} for i in range(25)}}
    assert not within_limits([many])
    assert within_limits([{**many, "required": [f"p{i}" for i in range(25)]}])
