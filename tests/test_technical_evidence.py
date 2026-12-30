"""Synthetic BA wire data. No live services, model or persisted DEV records."""

import asyncio
import json
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

import pytest
from httpx2 import AsyncClient, MockTransport, Request, Response

from ecommerce_store_qa.application.e2e_models import BaHandoffError, E2EUnavailableError
from ecommerce_store_qa.application.evidence_models import EvidenceExchange, TechnicalEvidence
from ecommerce_store_qa.application.planning_models import PlanRequest, PublishedProcess
from ecommerce_store_qa.application.session_service import ExchangeTooLargeError
from ecommerce_store_qa.application.technical_evidence import project_evidence, read_technical_evidence
from ecommerce_store_qa.domain.session import Operation, Session
from ecommerce_store_qa.infrastructure.ba_handoff import BaHandoffClient

type Payload = dict[str, Any]
type Pair = tuple[Payload, Payload]


def _object(**fields: Payload) -> Payload:
    return {"type": "object", "properties": fields, "required": list(fields)}


def _contract() -> Payload:
    text = {"type": "string"}
    error = _object(name=text, message=text, entity=text)
    phone = _object(id={"type": "string", "format": "uuid"}, name=text, mainPhoto=text, unused=text)
    problem = _object(
        status={"type": "integer", "format": "int32"},
        title=text,
        traceId=text,
        detail=text,
        code=text,
        errors={"type": "array", "items": error},
        missingProperties={"type": "array", "items": text},
    )

    def reply(media: str, schema: Payload) -> Payload:
        return {"content": {media: {"schema": schema}}}

    failure = reply("application/problem+json", {"$ref": "#/components/schemas/Problem"})
    return {
        "sourceIds": ["contract"],
        "method": "GET",
        "path": "/mobile-phones",
        "parameters": [
            {"in": "query", "name": "amount", "required": True, "schema": {"type": "integer", "format": "int32"}}
        ],
        "responses": {
            "200": reply("application/json", {"type": "array", "items": {"$ref": "#/components/schemas/Phone"}}),
            "400": failure,
            "500": failure,
        },
        "referenceSchemas": {"Problem": problem, "Phone": phone, "Other": {"$ref": "https://unused.invalid/"}},
    }


def _table(rows: list[tuple[str, str]]) -> str:
    return json.dumps(
        {"dataTable": {"rows": [{"cells": [{"value": v} for v in row]} for row in [("Field", "Value"), *rows]]}}
    )


def _variant(amount: int) -> list[Payload]:
    action = f"I request mobile phones with amount {amount}"
    outcome = "the mobile phone request fails with validation error"
    raw = {
        "status": "passed",
        "steps": [{"name": "When " + action}, {"name": "Then " + outcome}],
        "parameters": [{"name": "amount", "value": json.dumps(str(amount))}],
        "attachments": ["DO_NOT_FORWARD"],
    }
    facts = _table(
        [
            ("Code", "validation_failed"),
            ("StatusCode", "400"),
            ("ContentType", "application/problem+json"),
            ("ErrorCount", "1"),
            ("MissingPropertiesCount", "0"),
            ("ErrorName", "Positive"),
            ("ErrorMessage", "Positive amount"),
            ("ErrorEntity", "Amount"),
            ("StackTrace", "DO_NOT_FORWARD"),
        ]
    )
    return [
        {"sourceIds": [f"result{amount}"], "executionStatus": "passed", "content": json.dumps(raw)},
        {"sourceIds": [f"bdd{amount}"], "executionStatus": None, "content": "\n".join([action, outcome, facts])},
    ]


@pytest.fixture
def pair() -> Pair:
    op = {"service": "products", "method": "GET", "path": "/mobile-phones"}
    paths = {
        "contract": "sources/openapi.json#/paths/~1mobile-phones/get",
        "rule": "sources/validation-policies.json#/0",
    }
    for n in (0, -1):
        paths[f"result{n}"] = f"allure-results/result{n}-result.json"
        paths[f"bdd{n}"] = f"bdd/example.feature#case-{n}"
    sources = [
        {
            "id": k,
            "path": v,
            "service": "products",
            "title": "same title",
            "commitSha": "a" * 40,
            "bundleSha256": "b" * 64,
            "snapshotId": "snap",
        }
        for k, v in paths.items()
    ]
    cite = {"sourceIds": ["contract"]}
    step = {"id": "s", "actorId": "user", "kind": "start", "label": "Start", **cite}
    process = {
        "title": "Browse",
        "actors": [{"id": "user", "name": "Customer"}],
        "steps": [step],
        "transitions": [],
        "openQuestions": [],
        "acceptanceCriteria": [
            {
                "title": "Reject",
                "given": "Catalogue",
                "when": "Invalid",
                "then": "400",
                "sourceIds": ["result0", "result-1"],
            }
        ],
    }
    draft = {
        "schemaVersion": 1,
        "snapshotId": "snap",
        "evidenceExchangeId": str(uuid4()),
        "process": process,
        "sources": sources,
        "missingEvidence": [],
        "limitations": [],
    }
    handoff = {
        "id": str(uuid4()),
        "sessionId": str(uuid4()),
        "status": "published",
        "draftSha256": "c" * 64,
        "draft": draft,
        "approvedAt": "2026-01-01T00:00:00Z",
        "publishedAt": "2026-01-02T00:00:00Z",
        "jiraIssue": {"key": "TEST-1"},
        "request": {**op, "evidenceExchangeId": None},
    }
    bundle = {
        "schemaVersion": 1,
        "snapshotId": "snap",
        "service": "products",
        "contract": _contract(),
        "sources": [s.copy() for s in sources],
        "scenarios": _variant(0) + _variant(-1),
        "validationRules": [{"field": "Amount", "description": "Positive", "sourceIds": ["rule"]}],
    }
    exchange = {
        "id": draft["evidenceExchangeId"],
        "sessionId": handoff["sessionId"],
        "source": "rag",
        "request": {"kind": "operation-evidence", **op},
        "response": bundle,
    }
    return handoff, exchange


def _read(pair: Pair, status: int = 200) -> TechnicalEvidence:
    handoff, exchange = pair
    calls: list[str] = []

    def handle(request: Request) -> Response:
        assert request.method == "GET"
        calls.append(request.url.path)
        if len(calls) == 1:
            return Response(200, json=handoff)
        return Response(status, json=exchange, headers={"Location": "https://unused.invalid/"})

    async def run() -> TechnicalEvidence:
        async with AsyncClient(
            base_url="https://ba.invalid/", transport=MockTransport(handle), follow_redirects=True
        ) as http:
            session = Session(uuid4(), Operation.AUTHOR, "TEST-1", "snap", datetime.now(UTC))
            request = PlanRequest(ba_session_id=handoff["sessionId"], ba_run_id=handoff["id"], draft_sha256="c" * 64)
            _, projection = await read_technical_evidence(BaHandoffClient(http), session, request)
            return projection

    try:
        return asyncio.run(run())
    finally:
        base = f"/api/v1/sessions/{handoff['sessionId']}"
        assert calls == [
            f"{base}/runs/{handoff['id']}/handoff",
            f"{base}/exchanges/{handoff['draft']['evidenceExchangeId']}",
        ]


def test_read_and_project(pair: Pair) -> None:
    evidence = _read(pair)
    wire = evidence.model_dump(mode="json", by_alias=True)
    assert wire["parameters"] == [
        {"name": "amount", "in": "query", "required": True, "type": "integer", "format": "int32"}
    ]
    assert [r["status"] for r in wire["responses"]] == [200, 400, 500]
    assert [(f.pointer, f.format) for f in evidence.responses[0].fields] == [
        ("", None),
        ("/*", None),
        ("/*/id", "uuid"),
        ("/*/mainPhoto", None),
        ("/*/name", None),
    ]
    assert [(c.amount, c.source_ids, c.execution_status) for c in evidence.cases] == [
        (-1, ["result-1"], "passed"),
        (-1, ["bdd-1"], None),
        (0, ["result0"], "passed"),
        (0, ["bdd0"], None),
    ]
    assert evidence.cases[1].facts[0].value == "validation_failed"
    assert not evidence.gaps and "DO_NOT_FORWARD" not in json.dumps(wire)
    for name in ("sources", "scenarios"):
        pair[1]["response"][name].reverse()
    assert _read(pair) == evidence


@pytest.mark.parametrize("status", [404, 409, 403, 503, 302])
def test_failure_mapping(pair: Pair, status: int) -> None:
    with pytest.raises(BaHandoffError if status in {404, 409} else E2EUnavailableError):
        _read(pair, status)


@pytest.mark.parametrize(
    ("path", "bad"),
    [
        ("id", str(uuid4())),
        ("sessionId", str(uuid4())),
        ("request.kind", "unknown"),
        ("source", "agent"),
        ("response.snapshotId", "different"),
        ("response.contract.path", "/unrelated"),
        ("request.method", "POST"),
        ("response.sources.1.commitSha", "e" * 40),
        ("response.sources.1.bundleSha256", "d" * 64),
        ("response.sources.1.id", "contract"),
        ("response.sources.1.path", "wrong"),
        ("response.scenarios.0.sourceIds", ["unknown"]),
        ("response.contract.referenceSchemas.Phone", {"$ref": "#/components/schemas/Phone"}),
        ("response.contract.referenceSchemas.Phone", {"$ref": "https://unused.invalid/schema"}),
        ("response.contract.referenceSchemas.Phone.properties.id.type", "integer"),
    ],
)
def test_reject_inconsistent_exchange(pair: Pair, path: str, bad: object) -> None:
    node: Any = pair[1]
    *parents, last = path.split(".")
    for p in parents:
        node = node[int(p) if p.isdigit() else p]
    node[last] = bad
    with pytest.raises(BaHandoffError):
        _read(pair)


@pytest.mark.parametrize("failure", ["failed", "amount", "missing", "duplicate", "conflict"])
def test_optional_gap_is_local(pair: Pair, failure: str) -> None:
    rows = pair[1]["response"]["scenarios"]
    if failure == "failed":
        rows[0]["executionStatus"] = "failed"
    elif failure == "amount":
        rows[0]["content"] = rows[0]["content"].replace("amount 0", "amount -1")
    elif failure == "missing":
        rows.pop(1)
    else:
        copy = rows[1].copy()
        if failure == "conflict":
            copy["content"] = copy["content"].replace("validation_failed", "different")
        rows.append(copy)
    result = _read(pair)
    assert [c.amount for c in result.cases] == [-1, -1]
    assert [g.code for g in result.gaps] == ["conflicting_case" if failure == "conflict" else "unlinked_case"]


def test_projection_limit(pair: Pair) -> None:
    handoff, exchange = pair
    exchange["response"]["validationRules"][0]["description"] = "x" * 65536
    with pytest.raises(ExchangeTooLargeError):
        project_evidence(PublishedProcess.model_validate(handoff), EvidenceExchange.model_validate(exchange))


@pytest.mark.parametrize(
    ("amount", "outcome", "precondition"),
    [
        (3, "an empty mobile phone list is returned", "no mobile phones exist in the database"),
        (
            2,
            "the catalogue page contains exactly these phones in order",
            "the following phones are available in the catalogue",
        ),
        (1, "the read failure returns this safe problem", "mobile phone reads fail unexpectedly"),
    ],
)
def test_other_variants_follow_the_cited_criterion(pair: Pair, amount: int, outcome: str, precondition: str) -> None:
    h, x = pair
    criteria = h["draft"]["process"]["acceptanceCriteria"]
    criteria.append({**criteria[0], "sourceIds": ["result0"]})
    criteria[0]["sourceIds"] = ["result-1"]
    failed = amount == 1
    action = (
        "I send this request during the read failure" if failed else f"I request mobile phones with amount {amount}"
    )
    raw = {
        "status": "passed",
        "steps": [{"name": "Given " + precondition}, {"name": "When " + action}, {"name": "Then " + outcome}],
        "parameters": [],
    }
    table = (
        _table(
            [
                ("Method", "GET"),
                ("Path", "/mobile-phones?amount=1"),
                ("StatusCode", "500"),
                ("ContentType", "application/problem+json"),
                ("Code", "internal_error"),
                ("Title", "Server error"),
                ("Detail", "Safe error"),
                ("ErrorCount", "0"),
                ("MissingPropertiesCount", "0"),
            ]
        )
        if failed
        else _table([("StatusCode", "200")])
    )
    result, bdd, *_ = x["response"]["scenarios"]
    result["content"] = json.dumps(raw)
    bdd["content"] = "\n".join([precondition, action, outcome, table])
    evidence = _read(pair)
    assert not evidence.gaps
    assert [(c.criterion_index, c.amount, c.status) for c in evidence.cases if c.kind == "bdd"] == [
        (0, -1, 400),
        (1, amount, 500 if failed else 200),
    ]
    if failed:
        assert evidence.cases[-1].facts[0].value == "internal_error"
        bdd["content"] = bdd["content"].replace("/mobile-phones", "/other")
        assert _read(pair).gaps[0].criterion_index == 1


def test_missing_fact_reports_gap(pair: Pair) -> None:
    record = pair[1]["response"]["scenarios"][1]
    record["content"] = record["content"].replace("ErrorMessage", "Unknown")
    assert _read(pair).gaps[0].code == "unlinked_case"
