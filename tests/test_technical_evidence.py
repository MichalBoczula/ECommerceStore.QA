"""Synthetic BA wire data. No live services, model or persisted DEV records."""

import asyncio
import json
from base64 import b64encode
from collections.abc import Callable
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4, uuid5

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from httpx2 import AsyncClient, MockTransport, Request, Response
from pydantic import AnyHttpUrl, SecretStr
from test_sessions import MemoryRepository

from ecommerce_store_qa.api.app import create_app
from ecommerce_store_qa.application.e2e_models import BaHandoffError, E2EUnavailableError
from ecommerce_store_qa.application.evidence_models import EvidenceExchange, TechnicalEvidence
from ecommerce_store_qa.application.planning_models import PlanRequest, PublishedProcess
from ecommerce_store_qa.application.session_service import MAX_EXCHANGE_BYTES, ExchangeTooLargeError, canonical_json
from ecommerce_store_qa.application.technical_evidence import project_evidence, read_technical_evidence
from ecommerce_store_qa.domain.session import Operation, Session
from ecommerce_store_qa.infrastructure.ba_handoff import BaHandoffClient
from ecommerce_store_qa.infrastructure.settings import Settings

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


ROOT = "/api/v1/sessions"
HEADERS = {"X-Api-Key": "test-key"}


def _author(client: TestClient) -> str:
    return client.post(ROOT, json={"operation": "author", "snapshotId": "snap", "jiraIssueKey": "TEST-1"}).json()["id"]


def _pins(pair: Pair) -> Payload:
    h, _ = pair
    return {"baRunId": h["id"], "baSessionId": h["sessionId"], "draftSha256": h["draftSha256"]}


def _app(
    pair: Pair,
    store: MemoryRepository,
    reads: list[str],
    agent: Callable[[Request], Response] | None = None,
    version: str | None = None,
) -> FastAPI:
    h, x = pair
    settings = Settings(
        api_key=SecretStr("test-key"),
        ba_api_key=SecretStr("ba"),
        ba_api_url=AnyHttpUrl("https://ba.example"),
        e2e_github_token=SecretStr("github"),
        foundry_project_endpoint="https://qa.services.ai.azure.com/api/projects/dev",
        foundry_agent_version="1",
        planning_v2_agent_version=version,
    )

    def ba(request: Request) -> Response:
        reads.append(request.url.path)
        return Response(200, json=h if request.url.path.endswith("/handoff") else x)

    def github(request: Request) -> Response:
        reads.append(request.url.path)
        if request.url.path.endswith("/heads/main"):
            return Response(200, json={"object": {"sha": "b" * 40}})
        path = request.url.path.split("/contents/")[1]
        return Response(
            200,
            json={
                "type": "file",
                "path": path,
                "sha": "b" * 40,
                "encoding": "base64",
                "content": b64encode(b"Version: 1.1.0").decode(),
            },
        )

    def unexpected(_: Request) -> Response:
        pytest.fail("A v2 input must never reach the v1 agent")

    return create_app(
        settings,
        store,
        ba_transport=MockTransport(ba),
        github_transport=MockTransport(github),
        foundry_transport=MockTransport(agent or unexpected),
        foundry_token=lambda: "test-only",
    )


def test_planning_versions_and_offline_replay(pair: Pair) -> None:
    h, x = pair
    h["sessionId"] = x["sessionId"] = str(UUID(int=1))
    h["id"] = str(UUID(int=2))
    h["draft"]["evidenceExchangeId"] = x["id"] = str(UUID(int=3))
    pins = _pins(pair)
    enriched = {**pins, "planningVersion": 2}
    store = MemoryRepository()
    reads: list[str] = []
    with TestClient(_app(pair, store, reads), headers=HEADERS) as client:
        session = _author(client)
        old = f"{ROOT}/{session}/test-plans/{uuid4()}/input"
        first = client.put(old, json=pins)
        assert first.status_code == 200, first.text
        # Calculated on main before the v2 change, with the same deterministic BA and E2E fixture.
        assert first.json()["inputSha256"] == "cae420bb8cf442b21fff611f1fbaa4344747d3ee9480c88840239fcfa8c495e6"
        assert len(reads) == 9
        reads.clear()
        assert client.put(old, json=enriched).status_code == 409
        assert not reads
        plan_id = uuid4()
        plan = f"{ROOT}/{session}/test-plans/{plan_id}"
        url = plan + "/input"
        saved = client.put(url, json=enriched)
        assert saved.status_code == 200, saved.text
        assert reads == [
            f"{ROOT}/{h['sessionId']}/runs/{h['id']}/handoff",
            f"{ROOT}/{h['sessionId']}/exchanges/{x['id']}",
        ]
        context = saved.json()["context"]
        evidence = context["technicalEvidence"]
        assert evidence["exchangeId"] == x["id"] and evidence["snapshotId"] == "snap"
        assert len(evidence["cases"]) == 4 and not evidence["gaps"]
        assert "DO_NOT_FORWARD" not in saved.text
        assert context == {**first.json()["context"], "planningVersion": 2, "technicalEvidence": evidence}
        assert saved.json()["inputSha256"] == sha256(canonical_json(context).encode()).hexdigest()
        exchange = client.get(f"{ROOT}/{session}/exchanges/{plan_id}").json()
        assert exchange["request"] == enriched and exchange["response"] == context
        assert exchange["source"] == "planning"
        reads.clear()
        assert client.put(url, json=pins).status_code == 409
        assert client.put(url, json={**enriched, "draftSha256": "a" * 64}).status_code == 409
        assert client.put(plan, json=pins).status_code == 409
        assert client.put(plan, json=enriched).status_code == 503
        assert client.get(plan).status_code == 404
        blocked = {"criterionIndex": 0, "status": "blocked", "scenarios": [], "gaps": ["missing fixture"]}
        assert (
            client.post(
                plan + "/validate", json={"inputSha256": saved.json()["inputSha256"], "criteria": [blocked]}
            ).status_code
            == 409
        )
        assert not reads
    with TestClient(create_app(Settings(api_key=SecretStr("test-key")), store), headers=HEADERS) as restarted:
        assert restarted.put(url, json=enriched).content == saved.content
        assert restarted.put(old, json=pins).content == first.content
        key = (UUID(session), plan_id)
        original = store.exchanges[key]
        context["technicalEvidence"]["snapshotId"] = "wrong"
        store.exchanges[key] = replace(original, response_json=canonical_json(context))
        assert restarted.put(url, json=enriched).status_code == 409
        store.exchanges[key] = replace(original, request_json=canonical_json(pins))
        assert restarted.put(url, json=pins).status_code == 409


def test_strict_version_and_openapi(pair: Pair) -> None:
    reads: list[str] = []
    with TestClient(_app(pair, MemoryRepository(), reads), headers=HEADERS) as client:
        url = f"{ROOT}/{_author(client)}/test-plans/{uuid4()}"
        pins = _pins(pair)
        for endpoint in [url, url + "/input"]:
            for bad in (None, 1, 3, "2", 2.0, True):
                assert client.put(endpoint, json={**pins, "planningVersion": bad}).status_code == 400
            for extra in ("technicalEvidence", "url", "planning_version"):
                assert client.put(endpoint, json={**pins, "planningVersion": 2, extra: 2}).status_code == 400
        assert not reads
        schema = client.get("/openapi.json").json()
        operation = schema["paths"][ROOT + "/{session_id}/test-plans/{plan_id}/input"]["put"]
        choices = operation["requestBody"]["content"]["application/json"]["schema"]["anyOf"]
        assert {v["$ref"].split("/")[-1] for v in choices} == {"PlanRequest", "PlanRequestV2"}
        models = schema["components"]["schemas"]
        assert models["PlanRequestV2"]["properties"]["planningVersion"]["const"] == 2
        assert "technicalEvidence" in models["PlanningInputV2"]["required"]
        assert "planningVersion" not in models["PlanningInput"]["properties"]


def test_invalid_exchange_does_not_pin_e2e_or_save_planning(pair: Pair) -> None:
    reads: list[str] = []
    store = MemoryRepository()
    pair[1]["response"]["service"] = "other"
    with TestClient(_app(pair, store, reads), headers=HEADERS) as client:
        url = f"{ROOT}/{_author(client)}/test-plans/{uuid4()}/input"
        assert client.put(url, json={**_pins(pair), "planningVersion": 2}).status_code == 409
        assert len(reads) == 2 and not store.exchanges


def test_exact_v2_exchange_size_limit(pair: Pair) -> None:
    store = MemoryRepository()
    body = {**_pins(pair), "planningVersion": 2}
    draft = pair[0]["draft"]
    draft["limitations"] = ["x"]
    with TestClient(_app(pair, store, []), headers=HEADERS) as client:
        session = UUID(_author(client))
        base = f"{ROOT}/{session}/test-plans"
        first = uuid4()
        assert client.put(f"{base}/{first}/input", json=body).status_code == 200
        saved = store.exchanges[session, first]
        remaining = MAX_EXCHANGE_BYTES - len((saved.request_json + saved.response_json).encode())
        draft["limitations"][0] += "x" * remaining
        assert client.put(f"{base}/{uuid4()}/input", json=body).status_code == 200
        draft["limitations"][0] += "x"
        oversized = uuid4()
        assert client.put(f"{base}/{oversized}/input", json=body).status_code == 413
        assert (session, oversized) not in store.exchanges


def test_exact_projection_size_limit(pair: Pair) -> None:
    store = MemoryRepository()
    body = {**_pins(pair), "planningVersion": 2}
    rule = pair[1]["response"]["validationRules"][0]
    with TestClient(_app(pair, store, []), headers=HEADERS) as client:
        session = UUID(_author(client))
        base = f"{ROOT}/{session}/test-plans"
        first = client.put(f"{base}/{uuid4()}/input", json=body)
        projection = first.json()["context"]["technicalEvidence"]
        rule["description"] += "x" * (64 * 1024 - len(canonical_json(projection).encode()))
        assert client.put(f"{base}/{uuid4()}/input", json=body).status_code == 200
        rule["description"] += "x"
        oversized = uuid4()
        assert client.put(f"{base}/{oversized}/input", json=body).status_code == 413
        assert (session, oversized) not in store.exchanges


def _candidate(digest: str) -> dict[str, Any]:
    candidate = json.loads((Path(__file__).parent / "fixtures/model-plan-v2.json").read_text())
    for s in candidate["criteria"][0]["scenarios"]:
        s["assertions"] = [f"{c['field']} {c['check']} {c['expectedJson']}" for c in s["checks"]]
    return dict(inputSha256=digest, planningVersion=2, **candidate)


def test_v2_generation_validate_replay_and_tamper(pair: Pair) -> None:
    store = MemoryRepository()
    reads: list[str] = []

    def agent(request: Request) -> Response:
        reads.append("agent")
        body = json.loads(request.content)
        assert not body["store"] and not body["stream"]
        prepared = json.loads(body["input"])["preparedInput"]
        plan = _candidate(prepared["inputSha256"])
        part = {"type": "output_text", "text": json.dumps(plan)}
        return Response(
            200, json={"status": "completed", "output": [{"type": "message", "role": "assistant", "content": [part]}]}
        )

    pins = {**_pins(pair), "planningVersion": 2}
    with TestClient(_app(pair, store, reads, agent, "1"), headers=HEADERS) as client:
        session = _author(client)
        plan_id = uuid4()
        url = f"{ROOT}/{session}/test-plans/{plan_id}"
        prepared = client.put(url + "/input", json=pins).json()
        reads.clear()
        plan = _candidate(prepared["inputSha256"])
        receipt = client.post(url + "/validate", json=plan)
        assert receipt.status_code == 200, receipt.text
        assert receipt.json()["planSha256"] == sha256(canonical_json(plan).encode()).hexdigest()
        assert client.get(url).status_code == 404
        bad = deepcopy(plan)
        scenario = bad["criteria"][0]["scenarios"][0]
        scenario["assertions"][0] = "forged"
        assert client.post(url + "/validate", json=bad).status_code == 409
        scenario["assertions"][0] = "status equals 400"
        scenario["sourceIds"] = ["result0"]
        error = client.post(url + "/validate", json=bad)
        assert error.status_code == 409 and "historical_variant" in error.text
        assert not reads
        result = client.put(url, json=pins)
        assert result.status_code == 200, result.text
        assert result.json() == dict(plan=plan, receipt=receipt.json(), agentVersion="1")
        assert reads == ["agent"]
    with TestClient(create_app(Settings(api_key=SecretStr("test-key")), store), headers=HEADERS) as client:
        assert client.get(url).json() == result.json()
        assert client.put(url, json=pins).json() == result.json()
        key = (UUID(session), uuid5(plan_id, "qa-generated-plan-v1"))
        saved = store.exchanges[key]
        tampered = result.json()
        tampered["plan"] = bad
        tampered["receipt"]["planSha256"] = sha256(canonical_json(bad).encode()).hexdigest()
        store.exchanges[key] = replace(saved, response_json=canonical_json(tampered))
        assert client.get(url).status_code == 409


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        ("plan_mismatch", 502),
        ("invalid_schema", 502),
        ("model_timeout", 503),
        ("unknown", 503),
        ("wrong_pin", 503),
        ("bad_candidate", 502),
    ],
)
def test_v2_agent_failure_never_persists(pair: Pair, code: str, expected: int) -> None:
    calls: list[str] = []

    def agent(request: Request) -> Response:
        calls.append("agent")
        if code == "bad_candidate":
            digest = json.loads(json.loads(request.content)["input"])["preparedInput"]["inputSha256"]
            plan = _candidate(digest)
            plan["criteria"][0]["scenarios"][0]["checks"].pop()
            plan["criteria"][0]["scenarios"][0]["assertions"].pop()
            part = {"type": "output_text", "text": json.dumps(plan)}
            return Response(
                200,
                json={"status": "completed", "output": [{"type": "message", "role": "assistant", "content": [part]}]},
            )
        return Response(500, json={"metadata": {"qa_error_code": code}, "message": "PRIVATE_MODEL_TEXT"})

    version = "2" if code == "wrong_pin" else "1"
    with TestClient(_app(pair, MemoryRepository(), [], agent, version), headers=HEADERS) as client:
        url = f"{ROOT}/{_author(client)}/test-plans/{uuid4()}"
        result = client.put(url, json={**_pins(pair), "planningVersion": 2})
        assert result.status_code == expected and "PRIVATE_MODEL_TEXT" not in result.text
        assert client.get(url).status_code == 404
        assert calls == ([] if code == "wrong_pin" else ["agent"])


@pytest.mark.parametrize(
    ("body", "diagnostic"),
    [
        (
            {
                "status": "failed",
                "metadata": {"qa_error_code": "plan_mismatch", "qa_rule": "ordered_fixture", "qa_criterion_index": "0"},
            },
            "rule=ordered_fixture criterionIndex=0",
        ),
        (
            {"status": "incomplete", "output": [], "incomplete_details": {"reason": "max_output_tokens"}},
            "reason=max_output_tokens",
        ),
        (
            {
                "status": "failed",
                "metadata": {"qa_error_code": "invalid_schema", "qa_validation_kind": "extra_forbidden"},
            },
            "validationKind=extra_forbidden",
        ),
        (
            {"status": "failed", "metadata": {"qa_error_code": "model_http_error", "qa_provider_status": "429"}},
            "providerHttp=429",
        ),
        ({"status": "completed", "output": []}, "cause=invalid_assistant_message"),
        (
            {
                "status": "failed",
                "metadata": {
                    "qa_error_code": "plan_mismatch",
                    "qa_rule": "PRIVATE_KEY",
                    "qa_criterion_index": "0\\nPRIVATE_VALUE",
                },
            },
            "cause=plan_mismatch",
        ),
        ({"status": "failed", "metadata": {"qa_error_code": ["PRIVATE_CODE"]}}, "cause=unexpected_status"),
        ({"status": "incomplete", "incomplete_details": {"reason": "PRIVATE_REASON"}}, "cause=model_incomplete"),
        ({"status": "PRIVATE_STATUS"}, "cause=invalid_envelope"),
    ],
)
def test_agent_diagnostics(
    pair: Pair, caplog: pytest.LogCaptureFixture, body: dict[str, object], diagnostic: str
) -> None:
    plan_id = uuid4()

    def agent(request: Request) -> Response:
        assert request.headers["x-client-run-id"] == str(plan_id)
        return Response(200, json={**body, "error": {"message": "PRIVATE_MODEL_TEXT"}})

    with TestClient(_app(pair, MemoryRepository(), [], agent, "1"), headers=HEADERS) as client:
        url = f"{ROOT}/{_author(client)}/test-plans/{plan_id}"
        result = client.put(url, json={**_pins(pair), "planningVersion": 2})
        assert result.status_code == 502
        data = result.json()
        assert data["code"] == "agent_invalid_response"
        assert diagnostic in data["detail"] and diagnostic in caplog.text
        assert data["errors"][0]["entity"] == "qaPlanner"
        assert data["traceId"] == result.headers["X-Trace-Id"]
        assert f"traceId={data['traceId']} planId={plan_id}" in caplog.text
        assert "PRIVATE_" not in result.text + caplog.text
        assert client.get(url).status_code == 404


@pytest.mark.parametrize(
    ("rule", "reason", "explanation"),
    [
        ("case_variant", "no_match", "No BDD example"),
        ("case_variant", "ambiguous_match", "Several BDD examples"),
        ("blocked_required", "no_match", "No BDD case"),
        ("blocked_required", "ambiguous_match", "The evidence does not identify"),
        ("historical_variant", "missing_history", "No passing Allure"),
        ("historical_variant", "ambiguous_match", "Several historical"),
        ("historical_variant", "duplicate_source", "The scenario cites"),
        ("historical_variant", "wrong_history", "The citations do not match"),
        ("technical_variant", "wrong_technical_sources", "Technical citations"),
    ],
)
@pytest.mark.parametrize("http", [200, 500])
def test_binding_reason_reaches_client_and_log(
    pair: Pair, caplog: pytest.LogCaptureFixture, rule: str, reason: str, explanation: str, http: int
) -> None:
    def agent(_: Request) -> Response:
        return Response(
            http,
            json={
                "status": "failed",
                "metadata": {
                    "qa_error_code": "plan_mismatch",
                    "qa_rule": rule,
                    "qa_criterion_index": "0",
                    "qa_binding_reason": reason,
                    "message": "PRIVATE_VALUE",
                },
            },
        )

    with TestClient(_app(pair, MemoryRepository(), [], agent, "1"), headers=HEADERS) as client:
        url = f"{ROOT}/{_author(client)}/test-plans/{uuid4()}"
        result = client.put(url, json={**_pins(pair), "planningVersion": 2})
        data = result.json()
        assert result.status_code == 502 and data["code"] == "agent_invalid_response"
        assert data["detail"].startswith(f"Criterion 0. {explanation}")
        assert {"entity": "qaPlanner", "name": "bindingReason", "message": reason} in data["errors"]
        assert f"bindingReason={reason}" in data["detail"] and f"bindingReason={reason}" in caplog.text
        assert data["traceId"] == result.headers["X-Trace-Id"] and data["traceId"] in caplog.text
        assert "PRIVATE_" not in result.text + caplog.text
        assert client.get(url).status_code == 404


@pytest.mark.parametrize(
    ("code", "rule", "reason"),
    [
        ("plan_mismatch", "historical_variant", None),
        ("plan_mismatch", "historical_variant", "wrong_history\nPRIVATE_DATA"),
        ("plan_mismatch", "historical_variant", ["wrong_history"]),
        ("plan_mismatch", "historical_variant", "wrong_technical_sources"),
        ("plan_mismatch", "PRIVATE_RULE", "wrong_history"),
        ("invalid_schema", "historical_variant", "wrong_history"),
    ],
)
def test_ignore_untrusted_binding_reason(
    pair: Pair, caplog: pytest.LogCaptureFixture, code: str, rule: str, reason: object
) -> None:
    def agent(_: Request) -> Response:
        return Response(
            200,
            json={
                "status": "failed",
                "metadata": {
                    "qa_error_code": code,
                    "qa_rule": rule,
                    "qa_criterion_index": "0",
                    "qa_binding_reason": reason,
                },
            },
        )

    with TestClient(_app(pair, MemoryRepository(), [], agent, "1"), headers=HEADERS) as client:
        url = f"{ROOT}/{_author(client)}/test-plans/{uuid4()}"
        result = client.put(url, json={**_pins(pair), "planningVersion": 2})
        assert result.status_code == 502
        assert result.json()["detail"].startswith("Foundry returned an invalid functional plan.")
        for forbidden in ("bindingReason", "PRIVATE_", "wrong_history", "wrong_technical_sources"):
            assert forbidden not in result.text + caplog.text
