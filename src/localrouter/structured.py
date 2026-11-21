"""Structured output: OpenAI/OpenRouter `response_format` mapped onto the CLIs.

Claude (`--json-schema`) and Codex (`--output-schema`, for schemas inside OpenAI's strict
subset) constrain output natively. Everything else is asked for in the system prompt. Either
way the gateway validates the final answer against the schema before returning it, and asks
the model once to correct an answer that does not conform.
"""

import json
import re
from dataclasses import dataclass
from typing import Any

from jsonschema import exceptions, validators

OBJECT = {"type": "object"}


@dataclass(frozen=True)
class OutputSpec:
    kind: str  # "json_object" or "json_schema"
    schema: dict[str, Any]
    name: str | None = None
    description: str | None = None


class Invalid(Exception):
    pass


def parse_response_format(value):
    """Return an OutputSpec, or None for plain text; raise ValueError when unusable."""
    if value is None or value == {"type": "text"}:
        return None
    kind = value.get("type")
    if kind == "json_object" and set(value) == {"type"}:
        return OutputSpec("json_object", OBJECT)
    if kind != "json_schema" or set(value) != {"type", "json_schema"}:
        raise ValueError("response_format must be text, json_object or json_schema")
    spec = value["json_schema"]
    if not isinstance(spec, dict) or not set(spec) <= {"name", "schema", "strict", "description"}:
        raise ValueError("json_schema takes name, schema, strict and description")
    schema = spec.get("schema")
    if not isinstance(schema, dict):
        raise ValueError("json_schema.schema must be a JSON Schema object")
    if not isinstance(spec.get("strict", False), bool):
        raise ValueError("json_schema.strict must be a boolean")
    for field in ("name", "description"):
        if spec.get(field) is not None and not isinstance(spec[field], str):
            raise ValueError(f"json_schema.{field} must be a string")
    try:
        validators.validator_for(schema).check_schema(schema)
    except exceptions.SchemaError as exc:
        raise ValueError("json_schema.schema is not a valid JSON Schema") from exc
    # `strict` needs no special handling: every answer is validated before it is returned.
    return OutputSpec("json_schema", schema, spec.get("name"), spec.get("description"))


def openai_strict(schema):
    """True when OpenAI's strict structured outputs would accept the schema as given:
    the root is an object, and every object lists its properties, requires all of them
    and sets additionalProperties to false. Anything else is prompted for instead."""

    def ok(node):
        if isinstance(node, list):
            return all(ok(n) for n in node)
        if not isinstance(node, dict):
            return True
        if node.get("type") == "object" or "properties" in node:
            props = node.get("properties")
            if not isinstance(props, dict) or node.get("additionalProperties") is not False:
                return False
            if sorted(node.get("required", [])) != sorted(props):
                return False
        children = []
        for key in ("properties", "$defs", "definitions"):
            if isinstance(node.get(key), dict):
                children += node[key].values()
        children += [node[key] for key in ("items", "anyOf") if key in node]
        return all(ok(child) for child in children)

    return schema.get("type") == "object" and ok(schema)


def instructions(spec):
    if spec.kind == "json_object":
        return (
            "Reply with only a single JSON object. No prose before or after it and no "
            "Markdown code fences."
        )
    about = f" ({spec.name}{': ' + spec.description if spec.description else ''})"
    return (
        "Reply with only a single JSON value that conforms to the JSON Schema below"
        + (about if spec.name else "")
        + ". No prose before or after it and no Markdown code fences.\n"
        + json.dumps(spec.schema, ensure_ascii=False)
    )


def with_instructions(system, spec):
    return system + "\n\n" + instructions(spec) if spec else system


FENCE = re.compile(r"^```(?:json)?\s*\n(.*)\n```$", re.DOTALL)


def check(text, spec):
    """Return the answer as compact JSON text, or raise Invalid."""
    stripped = text.strip()
    match = FENCE.match(stripped)
    if match:
        stripped = match.group(1).strip()
    try:
        value = json.loads(stripped)
    except ValueError as exc:
        raise Invalid(f"the reply is not valid JSON ({exc.msg})") from None
    error = exceptions.best_match(
        validators.validator_for(spec.schema)(spec.schema).iter_errors(value)
    )
    if error is not None:
        where = "/".join(str(p) for p in error.absolute_path) or "the top level"
        raise Invalid(f"at {where}: {error.message[:300]}")
    return json.dumps(value, ensure_ascii=False)


def repair_prompt(problem, spec):
    return f"That reply did not match the required format: {problem}. " + instructions(spec)
