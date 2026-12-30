"""Resolve the selected fields only. Never fetch a reference or traverse unrelated schemas."""

from pydantic import JsonValue

from ecommerce_store_qa.application.evidence_models import Contract, Parameter, Reply, SchemaField

type Node = dict[str, JsonValue]

_PHONE = {"": "array", "/*": "object", "/*/id": "string", "/*/mainPhoto": "string", "/*/name": "string"}
_PROBLEM = {
    "": "object",
    "/code": "string",
    "/detail": "string",
    "/errors": "array",
    "/errors/*": "object",
    "/errors/*/entity": "string",
    "/errors/*/message": "string",
    "/errors/*/name": "string",
    "/missingProperties": "array",
    "/missingProperties/*": "string",
    "/status": "integer",
    "/title": "string",
    "/traceId": "string",
}


def _object(value: JsonValue) -> Node:
    if not isinstance(value, dict):
        raise ValueError
    return value


def _field(root: Node, schemas: Node, pointer: str, expected: str) -> SchemaField:
    node = root
    required = True
    seen: set[str] = set()
    parts = pointer.split("/")[1:]
    for depth in range(len(parts) + 1):
        while "$ref" in node:
            ref = node["$ref"]
            prefix = "#/components/schemas/"
            if not isinstance(ref, str) or not ref.startswith(prefix) or ref in seen or len(seen) + depth >= 12:
                raise ValueError
            seen.add(ref)
            node = _object(schemas[ref.removeprefix(prefix)])
        if depth == len(parts):
            break
        part = parts[depth]
        if part == "*":
            node = _object(node["items"])
            required = True
        else:
            names = node.get("required", [])
            if not isinstance(names, list):
                raise ValueError
            required = part in names
            node = _object(_object(node["properties"])[part])
    fmt = node.get("format")
    if node["type"] != expected or (fmt is not None and not isinstance(fmt, str)):
        raise ValueError
    if pointer == "/*/id" and fmt != "uuid":
        raise ValueError
    return SchemaField(pointer=pointer, type=expected, format=fmt, required=required)


def browse_contract(contract: Contract) -> tuple[list[Parameter], list[Reply]]:
    (amount,) = [p for p in contract.parameters if p.get("name") == "amount" and p.get("in") == "query"]
    schema = _object(amount["schema"])
    if amount["required"] is not True or schema.get("type") != "integer" or schema.get("format") != "int32":
        raise ValueError
    replies: list[Reply] = []
    for status in (200, 400, 500):
        media = "application/json" if status == 200 else "application/problem+json"
        fields = _PHONE if status == 200 else _PROBLEM
        content = _object(_object(contract.responses[str(status)])["content"])
        root = _object(_object(content[media])["schema"])
        replies.append(
            Reply(
                status=status,
                media_type=media,
                fields=[_field(root, contract.reference_schemas, k, v) for k, v in sorted(fields.items())],
            )
        )
    return [Parameter(name="amount", location="query", required=True, type="integer", format="int32")], replies
