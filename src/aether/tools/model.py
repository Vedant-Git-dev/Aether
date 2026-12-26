"""The registration-time tool model.

A tool is more than a JSON schema: it has an identity, a capability it
belongs to, one intent inside that capability, a one-line summary for the
prompt index, a declared risk, and the backends that can serve it. Those
fields are what make visibility, duplicate detection and the executor gate
possible. The provider wire format is a projection (`WireSpec`); the model
never sees `capability`, `intent`, `risk` or `backends`.
"""

from __future__ import annotations

import hashlib
import json
from copy import deepcopy
from dataclasses import asdict, dataclass, field, fields
from functools import cached_property, lru_cache
from typing import Any, Literal

from jsonschema import Draft202012Validator, ValidationError, validators
from pydantic import BaseModel, ConfigDict, create_model
from referencing import Registry
from referencing.exceptions import Unresolvable

from ..llm.types import WireSpec, with_plain_param

Risk = Literal["read", "write", "external"]

MAX_SUMMARY = 90


def claim_key(name: str) -> str:
    return name.casefold().replace(".", "__")


def digest(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


class FieldError(ValueError):
    def __init__(self, field: str, hint: str, *, code: str = "value"):
        self.code = code
        self.field = field
        self.hint = hint
        super().__init__(f"{field}: {hint}")


@dataclass(frozen=True)
class PreparedCall:
    arguments: dict[str, Any]
    present: frozenset[str]
    definition_revision: str
    references: dict[str, str] = field(default_factory=dict)
    destination: dict[str, Any] = field(default_factory=dict)


def _properties(validator, properties, instance, schema):
    if isinstance(instance, dict):
        if "additionalProperties" not in schema and "patternProperties" not in schema:
            for key in instance.keys() - properties.keys():
                yield ValidationError("Remove this unexpected field.", path=[key])
        for key in schema.get("required", ()):
            if isinstance(instance.get(key), str) and not instance[key].strip():
                yield ValidationError("Provide a non-empty value.", path=[key])
    yield from Draft202012Validator.VALIDATORS["properties"](
        validator, properties, instance, schema
    )


_Validator = validators.extend(
    Draft202012Validator,
    {"properties": _properties},
    type_checker=Draft202012Validator.TYPE_CHECKER.redefine(
        "integer", lambda _, value: type(value) is int
    ),
)


def validate_arguments(schema: dict[str, Any], params: Any, *, plain: bool = False) -> None:
    if not isinstance(params, dict):
        raise FieldError("arguments", "Provide an object.")
    for key in params:
        if not isinstance(key, str) or (key.startswith("_") and not (plain and key == "_plain")):
            raise FieldError(str(key), "Remove this reserved field.")
    try:
        json.dumps(params, allow_nan=False)
    except (ValueError, TypeError, RecursionError) as exc:
        raise FieldError("arguments", "Provide finite JSON values.") from exc
    try:
        error = next(_Validator(schema, registry=Registry()).iter_errors(params), None)
    except (Unresolvable, RecursionError, TypeError, ValueError) as exc:
        raise FieldError("arguments", "The input definition needs review.") from exc
    if error is None:
        return
    path = list(error.absolute_path)
    if error.validator == "required":
        path.append(next(k for k in error.validator_value if k not in error.instance))
    elif error.validator == "additionalProperties":
        path.extend(k for k in error.instance if k not in error.schema.get("properties", {}))
    hint = {
        "properties": error.message,
        "required": "Provide this required field.",
        "additionalProperties": "Remove this unexpected field.",
        "type": f"Expected {error.validator_value}.",
        "enum": "Choose one of the listed values.",
    }.get(error.validator, f"Check the {error.validator} constraint.")
    code = {"required": "missing", "additionalProperties": "unexpected", "type": "type"}.get(
        error.validator, "value"
    )
    if error.validator == "properties" and path and path[-1] not in error.validator_value:
        code = "unexpected"
    raise FieldError(".".join(map(str, path)) or "arguments", hint, code=code)


def _py_type(schema: dict[str, Any]) -> Any:
    kind = schema.get("type")
    if kind == "string":
        return str
    if kind == "integer":
        return int
    if kind == "number":
        return float
    if kind == "boolean":
        return bool
    if kind == "array":
        return list[Any]
    if kind == "object":
        return dict[str, Any]
    return Any


def model_from_schema(name: str, schema: dict[str, Any]) -> type[BaseModel]:
    """Keep the legacy schema projection stable for stored definition digests."""
    properties = schema.get("properties") or {}
    required = set(schema.get("required") or ())
    fields: dict[str, Any] = {}
    for key, prop in properties.items():
        if key == "_plain" or not key.isidentifier():
            # the wire schema still carries it; a generated model only
            # types the fields a Python keyword can name
            continue
        py = _py_type(prop if isinstance(prop, dict) else {})
        if key in required:
            fields[key] = (py, ...)
        else:
            fields[key] = (py | None, None)
    return _input_model(name, tuple(fields.items()))


@lru_cache(maxsize=128)
def _input_model(name: str, shape: tuple) -> type[BaseModel]:
    # Registration can repeat after reconnects. Share only the generated type
    # projection, never descriptions, argument values or validation policy.
    return create_model(
        f"{name.replace('.', '_').replace('-', '_')}_input",
        __config__=ConfigDict(extra="allow"),
        **dict(shape),
    )


@dataclass(frozen=True)
class ToolBehavior:
    """Trusted execution semantics, not permission to invoke a tool."""

    mode: Literal["reuse", "live", "effect", "unknown"]
    retention: Literal["none", "reference", "excerpt"] = "none"
    background: bool = False

    def __post_init__(self):
        if (
            self.mode not in ("reuse", "live", "effect", "unknown")
            or self.retention not in ("none", "reference", "excerpt")
            or type(self.background) is not bool
        ):
            raise ValueError("Invalid tool behavior")
        if self.protected and (self.retention != "none" or self.background):
            raise ValueError("Only observations support retention or passive use")

    @property
    def protected(self) -> bool:
        return self.mode in ("effect", "unknown")


@dataclass(frozen=True)
class ToolSpec:
    """One tool as the registry knows it."""

    id: str  # "email.send"
    capability: str  # "email"
    intent: str  # "send"
    summary: str  # one line for the prompt index, at most 90 chars
    description: str
    risk: Risk = "read"
    input_model: type[BaseModel] | None = None
    # the wire schema the provider sees. Required for schemas that carry
    # descriptions and constraints a generated model cannot reproduce.
    raw_schema: dict[str, Any] | None = None
    backends: tuple[str, ...] = field(default_factory=tuple)
    aliases: tuple[str, ...] = field(default_factory=tuple)
    core: bool = False
    # The declared policy. None means no manifest declared one — the
    # production boot refuses that (tools.manifest_audit) and the classifier
    # asks, so an unlisted tool can never run on a weaker rule by accident.
    decision: Literal["allow", "approval"] | None = None
    # owner: only the owner's own message or an approved card may run it.
    provenance: Literal["none", "owner"] = "none"

    grant_capability: str = ""
    effect: Literal["read", "write", "destructive", "external"] | None = None
    auth_mode: Literal["oauth", "token"] | None = None
    required_scopes: tuple[str, ...] = ()
    account: str = ""
    revision: str = ""
    remote_name: str = ""
    behavior: ToolBehavior | None = None

    @property
    def pageable(self):
        return (
            not self.behavior.protected
            and self.id not in ("tools.load", "tools.search")
            and "result_cursor" not in (self.raw_schema or {}).get("properties", {})
        )

    def _default_behavior(self):
        if (
            self.effect in ("destructive", "write")
            or self.risk == "write"
            or (self.risk == "external" and self.decision and not self.remote_name)
        ):
            return ToolBehavior("effect")
        if self.risk == "read" and self.effect in (None, "read") and self.decision:
            return ToolBehavior("reuse")
        return ToolBehavior("unknown")

    @property
    def claim_keys(self) -> set[str]:
        return {claim_key(name) for name in (self.id, self.wire_name, *self.aliases) if name}

    @cached_property
    def definition_digest(self) -> str:
        data = {f.name: getattr(self, f.name) for f in fields(self) if f.name != "input_model"}
        # Preserve legacy bindings when the execution contract is unchanged.
        data.pop("behavior")
        if self.behavior != self._default_behavior():
            data["behavior"] = asdict(self.behavior)
        if self.input_model is not None:
            data["input_model"] = self.input_model.model_json_schema()
        return digest(data)

    def __post_init__(self) -> None:
        if self.behavior is None:
            object.__setattr__(self, "behavior", self._default_behavior())
        if not isinstance(self.behavior, ToolBehavior) or (
            not self.behavior.protected
            and (
                not self.decision
                or self.remote_name
                or self.effect in ("write", "destructive")
                or self.risk == "write"
            )
        ):
            raise ValueError("Unreviewed or mutating tools cannot declare observations")
        if not self.id or "." not in self.id:
            raise ValueError(f"tool id must be capability.intent, got {self.id!r}")
        if not self.capability or not self.intent:
            raise ValueError(f"tool {self.id!r} needs a capability and an intent")
        if self.risk not in ("read", "write", "external"):
            raise ValueError(f"tool {self.id!r} has an unknown risk {self.risk!r}")
        if self.decision not in (None, "allow", "approval"):
            raise ValueError(f"tool {self.id!r} has an unknown decision {self.decision!r}")
        if self.provenance not in ("none", "owner"):
            raise ValueError(f"tool {self.id!r} has an unknown provenance {self.provenance!r}")
        if len(self.summary) > MAX_SUMMARY:
            raise ValueError(
                f"tool {self.id!r} summary is {len(self.summary)} chars — "
                f"the limit is {MAX_SUMMARY}"
            )
        if self.raw_schema is not None:
            object.__setattr__(self, "raw_schema", deepcopy(self.raw_schema))
        if self.input_model is None and self.raw_schema is not None:
            object.__setattr__(self, "input_model", model_from_schema(self.id, self.raw_schema))

    def index_line(self) -> str:
        """The one line the model gets before it loads the schema."""
        return f"{self.wire_name} — {self.summary}"

    @property
    def wire_name(self) -> str:
        """Provider-safe callable name: dots are not valid in function names."""
        return self.id.replace(".", "__")

    def json_schema(self) -> dict[str, Any]:
        """The wire schema, with the shared `_plain` argument."""
        if self.raw_schema is not None:
            return with_plain_param(deepcopy(self.raw_schema))
        if self.input_model is not None:
            return with_plain_param(self.input_model.model_json_schema())
        return with_plain_param({"type": "object", "properties": {}})

    def wire(self) -> WireSpec:
        return WireSpec(
            name=self.wire_name,
            description=self.description,
            input_schema=self.json_schema(),
            source=self.backends[0] if self.backends else "native",
        )

    def prepare(self, params: dict[str, Any]) -> PreparedCall:
        schema = self.raw_schema if self.raw_schema is not None else self.json_schema()
        if schema == {"type": "object"} or not schema:
            schema = {"type": "object", "properties": {}}
        validate_arguments(schema, params)
        if self.raw_schema is None and self.input_model is not None:
            try:
                model = self.input_model.model_validate(params, strict=True)
            except ValueError as exc:
                raise FieldError("arguments", "Check the supplied fields.") from exc
            params = model.model_dump(exclude_unset=True, by_alias=True)
        return PreparedCall(deepcopy(params), frozenset(params), self.definition_digest)

    def accepts(self, params: dict[str, Any]) -> bool:
        try:
            self.prepare(params)
        except FieldError:
            return False
        return True
