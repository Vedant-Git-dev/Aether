"""Request-scoped tool declarations. Canonical validation stays in the tool gate."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Any

from ..config import TOOL_ROUTES
from .base import ProviderError
from .types import Turn, WireSpec


@dataclass
class Projection:
    tools: list[WireSpec]
    fields: dict[str, tuple[str, str]] = field(default_factory=dict)
    strict_names: set[str] = field(default_factory=set)
    local: list[tuple] = field(default_factory=list)

    def declarations(self, mapper):
        payload = mapper(self.tools)
        for item in payload:
            declaration = item.get("function", item)
            if declaration.get("name") in self.strict_names:
                declaration["strict"] = True
        return payload

    @property
    def strict(self) -> bool:
        return bool(self.strict_names)

    def decode(self, turn: Turn) -> Turn:
        for call in turn.tool_calls:
            if turn.stop_reason != "tool_use":
                call.parse_error = "Incomplete model response."
                continue
            if not isinstance(call.name, str) or call.name not in self.fields or call.parse_error:
                continue
            wire, canonical = self.fields[call.name]
            args = dict(call.arguments)
            if wire in args:
                if canonical in args or not isinstance(args[wire], str):
                    call.parse_error = "Supply one text value for this field."
                    continue
                args[canonical] = [args.pop(wire)]
                call.arguments = args
        return turn


def project(
    tools: list[WireSpec],
    *,
    strict_limits: dict[str, int] | None = None,
    private_output: dict | None = None,
    mixed: bool = False,
    single_fields: dict[str, tuple[str, str]] | None = None,
) -> Projection:
    result = Projection([])
    for spec in tools:
        schema = spec.input_schema
        if single_fields and spec.name in single_fields:
            wire, canonical = single_fields[spec.name]
            props = schema.get("properties", {})
            array = props.get(canonical)
            if (
                not isinstance(array, dict)
                or array.get("type") != "array"
                or not isinstance(array.get("items"), dict)
                or array["items"].get("type") != "string"
                or wire in props
                or array.get("minItems", 0) > 1
                or array.get("maxItems", 1) < 1
                or schema.keys()
                - {"type", "properties", "required", "additionalProperties", "description", "title"}
            ):
                raise ProviderError("Single-value input is unavailable for this definition.")
            schema = {
                **schema,
                "properties": {k: v for k, v in props.items() if k != canonical}
                | {wire: array["items"]},
                "required": [wire if k == canonical else k for k in schema.get("required", [])],
            }
            description = spec.description
            if spec.name == "tools__load":
                description = "Load one tool by name. " + description
            spec = replace(spec, input_schema=schema, description=description)
            result.fields[spec.name] = (wire, canonical)
            result.local.extend(
                (spec.name, "properties", canonical, k)
                for k in array.keys() - {"type", "items", "description"}
            )
        result.tools.append(spec)
    if not strict_limits or not tools:
        return result

    costs = dict.fromkeys(
        ("tools", "optional", "unions", "properties", "depth", "characters", "enums"), 0
    )
    local = []

    def close(node: dict, path: tuple, depth: int = 1) -> dict:
        if not isinstance(node, dict) or node.keys() - {
            "type",
            "properties",
            "required",
            "additionalProperties",
            "items",
            "anyOf",
            "description",
            "enum",
            "minimum",
            "maximum",
            "minLength",
            "maxLength",
            "minItems",
            "maxItems",
        }:
            raise ValueError
        kind = node.get("type")
        types = kind if isinstance(kind, list) else [kind]
        if "anyOf" in node:
            if node.keys() - {"anyOf", "description"} or not node["anyOf"] or len(path) == 1:
                raise ValueError
        elif not types or any(
            t not in ("object", "array", "string", "number", "integer", "boolean", "null")
            for t in types
        ):
            raise ValueError
        if len(path) == 1 and kind != "object":
            raise ValueError
        if ("array" in types) != ("items" in node) or ("object" in types) != ("properties" in node):
            raise ValueError
        costs["depth"] = max(costs["depth"], depth)
        if "enum" in node:
            values = node["enum"]
            if (
                not isinstance(values, list)
                or not values
                or any(isinstance(v, (dict, list)) for v in values)
            ):
                raise ValueError
            size = sum(len(v) for v in values if isinstance(v, str))
            if (
                len(values) > strict_limits.get("large_enum", len(values))
                and size > strict_limits["enum_characters"]
            ):
                raise ValueError
            costs["characters"] += size
            costs["enums"] += len(values)
        out = dict(node)
        for key in ("minimum", "maximum", "minLength", "maxLength", "minItems", "maxItems"):
            if key in out:
                local.append((*path, key))
                del out[key]
        if isinstance(node.get("type"), list):
            costs["unions"] += 1
        if "anyOf" in node:
            costs["unions"] += 1
            out["anyOf"] = [
                close(branch, (*path, "anyOf", i), depth) for i, branch in enumerate(node["anyOf"])
            ]
        if "items" in node:
            out["items"] = close(node["items"], (*path, "items"), depth + 1)
        if node.get("type") == "object" or "properties" in node:
            if node.get("additionalProperties", False) is not False or "properties" not in node:
                raise ValueError
            props = node["properties"]
            if not isinstance(props, dict) or not set(node.get("required", [])).issubset(props):
                raise ValueError
            costs["properties"] += len(props)
            costs["characters"] += sum(map(len, props))
            costs["optional"] += len(props.keys() - set(node.get("required", [])))
            out["additionalProperties"] = False
            out["properties"] = {
                k: close(v, (*path, "properties", k), depth + 1) for k, v in props.items()
            }
        return out

    try:
        closed = []
        names = set()
        for tool in result.tools:
            previous = costs.copy()
            start = len(local)
            try:
                schema = close(tool.input_schema, (tool.name,))
            except ValueError:
                if not mixed:
                    return result
                costs = previous
                del local[start:]
                closed.append(tool)
            else:
                closed.append(replace(tool, input_schema=schema))
                names.add(tool.name)
                costs["tools"] += 1
        if private_output is not None:
            close(private_output, ("output",))
    except (ValueError, TypeError, RecursionError):
        return result
    if all(costs[k] <= strict_limits[k] for k in costs.keys() & strict_limits.keys()):
        result.tools = closed
        result.strict_names = names
        result.local.extend(local)
    return result


class ToolAdapter:
    name: str
    client: Any
    model: str

    @property
    def scope(self) -> tuple:
        return (
            self._replay_id,
            id(self.client),
            self.name,
            self.model,
            str(getattr(self.client, "base_url", "")),
        )

    def projection(self, tools: list[WireSpec]) -> Projection:
        route = TOOL_ROUTES.get(self.name)
        fields = {"tools__load": ("name", "ids")}
        limits = None
        if route:
            key = (self.scope[-1], self.model)
            fields.update(route.single_fields.get(key, {}))
            limits = route.strict_limits.get(key)
            if limits and route.keyword == "parameters":
                limits = {**limits, "optional": 0}
        return project(
            tools, strict_limits=limits, single_fields=fields, mixed=self.name == "anthropic"
        )

    async def request(
        self, create, kwargs: dict, tools: list[WireSpec], declarations
    ) -> tuple[Projection, Any]:
        projection = self.projection(tools)
        if tools:
            kwargs["tools"] = projection.declarations(declarations)
        if projection.strict and self.name == "openai":
            kwargs["parallel_tool_calls"] = False
        try:
            try:
                response = await create(**kwargs)
            except Exception as exc:
                param = getattr(exc, "param", None)
                schema_error = getattr(exc, "code", None) == "invalid_function_parameters" or (
                    isinstance(param, str)
                    and param.startswith(("tools[", "tools."))
                    and param.endswith((".strict", ".input_schema", ".parameters"))
                )
                if (
                    not projection.strict
                    or getattr(exc, "status_code", None) not in (400, 422)
                    or not schema_error
                ):
                    raise
                projection = project(tools, single_fields=projection.fields)
                kwargs["tools"] = declarations(projection.tools)
                kwargs.pop("parallel_tool_calls", None)
                response = await create(**kwargs)
        except Exception as exc:
            raise ProviderError(f"{self.name} call failed: {exc}") from exc
        return projection, response


def offer_size(provider, tools: list[WireSpec]) -> int:
    """Count the actual adapter declarations including strict and cache metadata."""
    import json

    route = TOOL_ROUTES.get(provider.name)
    projection = (
        provider.projection(tools) if hasattr(provider, "projection") else Projection(tools)
    )
    if route and route.keyword == "parameters_json_schema":
        from .gemini_provider import tools_to_gemini

        payload = tools_to_gemini(projection.tools, keyword=route.keyword)
    elif route and route.keyword == "input_schema":
        from .anthropic_provider import tools_to_anthropic

        payload = projection.declarations(tools_to_anthropic)
    else:
        from .openai_provider import tools_to_openai

        payload = projection.declarations(tools_to_openai)
    return len(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode())
