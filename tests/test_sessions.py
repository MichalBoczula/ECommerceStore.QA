from base64 import b64decode, b64encode
from hashlib import sha256
from json import dumps, loads
from os import getenv
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from httpx2 import MockTransport, ReadTimeout, Request, Response
from pydantic import AnyHttpUrl, SecretStr
from pymongo import MongoClient

from ecommerce_store_qa.api.app import create_app
from ecommerce_store_qa.application.authoring_context import CONTEXT_PATHS
from ecommerce_store_qa.application.e2e_models import E2E_REPOSITORY, FEATURE_PATH, MANAGED_FEATURE
from ecommerce_store_qa.domain.session import Exchange, Session
from ecommerce_store_qa.infrastructure.settings import Settings


class MemoryRepository:
    def __init__(self) -> None:
        self.sessions: dict[UUID, Session] = {}
        self.exchanges: dict[tuple[UUID, UUID], Exchange] = {}

    async def add_session(self, session: Session) -> None:
        self.sessions[session.id] = session

    async def get_session(self, session_id: UUID) -> Session | None:
        return self.sessions.get(session_id)

    async def get_exchange(self, session_id: UUID, exchange_id: UUID) -> Exchange | None:
        return self.exchanges.get((session_id, exchange_id))

    async def store_exchange(self, exchange: Exchange) -> Exchange:
        return self.exchanges.setdefault((exchange.session_id, exchange.id), exchange)


def _exercise_session(client: TestClient) -> tuple[str, str, dict[str, str]]:
    headers = {"X-Api-Key": "test-only-key"}
    assert client.get("/health/live").status_code == 200
    assert client.get("/health/ready").status_code == 200
    assert client.post("/api/v1/sessions", json={"operation": "author"}).status_code == 401
    invalid = client.post("/api/v1/sessions", json={"operation": "invalid"}, headers=headers)
    assert invalid.status_code == 400
    assert invalid.headers["content-type"] == "application/problem+json"
    assert invalid.json()["traceId"] == invalid.headers["x-trace-id"]
    created = client.post(
        "/api/v1/sessions",
        json={"operation": "author", "jiraIssueKey": "STORE-12", "snapshotId": "snapshot-1"},
        headers=headers,
    )
    assert created.status_code == 201, created.text
    session_url = f"/api/v1/sessions/{created.json()['id']}"
    assert client.get(session_url, headers=headers).json() == created.json()
    exchange_url = f"{session_url}/exchanges/{uuid4()}"
    assert client.get(exchange_url, headers=headers).status_code == 404
    capture = {
        "source": "agent",
        "request": {"$key.with.dots": "test prompt", "context": ["doc-1"]},
        "response": {"answer": "test answer"},
        "model": "synthetic-test-model",
    }
    recorded = client.put(exchange_url, json=capture, headers=headers)
    assert recorded.status_code == 200, recorded.text
    assert recorded.json()["request"] == capture["request"]
    assert recorded.json()["response"] == capture["response"]
    assert client.put(exchange_url, json=capture, headers=headers).json() == recorded.json()
    changed = client.put(exchange_url, json={**capture, "response": {"answer": "changed"}}, headers=headers)
    assert changed.status_code == 409
    assert client.get(exchange_url, headers=headers).json() == recorded.json()
    oversized = client.put(
        f"{session_url}/exchanges/{uuid4()}",
        json={**capture, "response": "x" * (256 * 1024)},
        headers=headers,
    )
    assert oversized.status_code == 413
    unknown_session_url = f"/api/v1/sessions/{uuid4()}/exchanges/{uuid4()}"
    assert client.put(unknown_session_url, json=capture, headers=headers).status_code == 404
    return session_url, exchange_url, headers


def test_session_and_immutable_capture() -> None:
    app = create_app(Settings(api_key=SecretStr("test-only-key")), MemoryRepository())
    with TestClient(app) as client:
        _exercise_session(client)
        schema = client.get("/openapi.json").json()
        operation = schema["paths"]["/api/v1/sessions"]["post"]
        assert "422" not in operation["responses"]
        assert operation["responses"]["400"]["content"]["application/problem+json"]["schema"] == {
            "$ref": "#/components/schemas/ProblemDetails"
        }
        assert operation["security"]


def test_author_and_publish_e2e_from_published_ba_handoff() -> None:
    ba_session, ba_run = str(uuid4()), str(uuid4())
    source_id = "products-openapi"
    published_at = "2026-11-22T10:00:00Z"
    draft = {
        "snapshotId": "snapshot-1",
        "evidenceExchangeId": str(uuid4()),
        "process": {
            "acceptanceCriteria": [
                {
                    "title": "Open a smartphone from the catalog",
                    "given": "The catalog lists an active smartphone",
                    "when": "A customer opens its details",
                    "then": "The details show that smartphone and its specifications",
                    "sourceIds": [source_id],
                }
            ]
        },
        "sources": [
            {
                "id": source_id,
                "snapshotId": "snapshot-1",
                "service": "products",
                "path": "sources/openapi.json#/paths/~1mobile-phones/get",
                "commitSha": "a" * 40,
            }
        ],
    }
    ba_state = {"status": "draft", "method": "GET"}
    ba_reads: list[str] = []

    def ba(request: Request) -> Response:
        assert request.headers["x-api-key"] == "test-ba-key"
        assert "authorization" not in request.headers
        assert request.method == "GET"
        assert request.url.path == f"/api/v1/sessions/{ba_session}/runs/{ba_run}/handoff"
        ba_reads.append(request.url.path)
        return Response(
            200,
            json={
                "id": ba_run,
                "sessionId": ba_session,
                "status": ba_state["status"],
                "approvedAt": published_at,
                "publishedAt": published_at,
                "draftSha256": "b" * 64,
                "request": {"service": "products", "method": ba_state["method"], "path": "/mobile-phones"},
                "draft": draft,
                "jiraIssue": {"key": "STORE-12"},
            },
        )

    repo_api = f"/repos/{E2E_REPOSITORY}"
    main_sha = "c" * 40
    blob_sha = "d" * 40
    github_writes: list[str] = []
    pulls: list[dict[str, object]] = []
    updated_features: list[str] = []

    def github(request: Request) -> Response:
        assert request.url.host == "api.github.com"
        assert request.headers["authorization"] == "Bearer test-github-token"
        assert "x-api-key" not in request.headers
        method, path = request.method, request.url.path
        if method == "GET":
            if path == f"{repo_api}/pulls":
                assert request.url.params["base"] == "main"
                return Response(200, json=pulls)
            if path == f"{repo_api}/git/ref/heads/main":
                return Response(200, json={"object": {"sha": main_sha}})
            assert path == f"{repo_api}/contents/{FEATURE_PATH}"
            initial = b64encode((MANAGED_FEATURE + "\nFeature: Starter\n").encode()).decode()
            return Response(200, json={"sha": blob_sha, "encoding": "base64", "content": initial})

        github_writes.append(f"{method} {path}")
        payload = loads(request.content)
        if path == f"{repo_api}/git/refs":
            assert method == "POST" and payload["sha"] == main_sha
            assert payload["ref"].startswith("refs/heads/qa/catalog-phone-details-")
            return Response(201)
        if path == f"{repo_api}/contents/{FEATURE_PATH}":
            assert method == "PUT" and payload["sha"] == blob_sha
            updated_features.append(b64decode(payload["content"]).decode())
            return Response(200)
        assert method == "POST" and path == f"{repo_api}/pulls"
        assert payload["base"] == "main"
        assert "qa-feature-sha256:" in payload["body"]
        pulls.append({"number": 42, "head": {"ref": payload["head"]}, "body": payload["body"]})
        raise ReadTimeout("The pull request was created before the response timed out", request=request)

    app = create_app(
        Settings(
            api_key=SecretStr("test-only-key"),
            ba_api_url=AnyHttpUrl("https://ba.example/"),
            ba_api_key=SecretStr("test-ba-key"),
            e2e_github_token=SecretStr("test-github-token"),
        ),
        MemoryRepository(),
        ba_transport=MockTransport(ba),
        github_transport=MockTransport(github),
    )
    headers = {"X-Api-Key": "test-only-key"}
    with TestClient(app) as client:
        created = client.post(
            "/api/v1/sessions",
            json={"operation": "author", "jiraIssueKey": "STORE-12", "snapshotId": "snapshot-1"},
            headers=headers,
        )
        assert created.status_code == 201
        url = f"/api/v1/sessions/{created.json()['id']}/e2e-proposals/{uuid4()}"
        selection = {"baSessionId": ba_session, "baRunId": ba_run, "criterionIndex": 0}
        unapproved = client.put(url, json=selection, headers=headers)
        assert unapproved.status_code == 409
        assert unapproved.json()["code"] == "ba_handoff_required"

        ba_state.update(status="published", method="POST")
        wrong_operation = client.put(url, json=selection, headers=headers)
        assert wrong_operation.status_code == 409
        assert wrong_operation.json()["code"] == "unsupported_e2e_proposal"

        ba_state["method"] = "GET"
        authored = client.put(url, json=selection, headers=headers)
        assert authored.status_code == 200, authored.text
        proposal = authored.json()
        assert proposal["path"] == FEATURE_PATH
        assert proposal["provenance"]["baRunId"] == ba_run
        assert proposal["provenance"]["criterion"]["sourceIds"] == [source_id]
        assert "When I open a listed smartphone" in proposal["feature"]
        assert client.put(url, json=selection, headers=headers).json() == proposal
        assert len(ba_reads) == 3
        assert not github_writes

        publish_url = f"{url}/pull-request"
        stale = client.put(publish_url, json={"featureSha256": "0" * 64}, headers=headers)
        assert stale.status_code == 409
        assert not github_writes

        review = {"featureSha256": proposal["featureSha256"]}
        assert client.put(publish_url, json=review, headers=headers).status_code == 503
        receipt = client.put(publish_url, json=review, headers=headers)
        assert receipt.status_code == 200, receipt.text
        assert receipt.json()["url"] == f"https://github.com/{E2E_REPOSITORY}/pull/42"
        assert client.put(publish_url, json=review, headers=headers).json() == receipt.json()

    assert len(ba_reads) == 5
    assert github_writes == [
        f"POST {repo_api}/git/refs",
        f"PUT {repo_api}/contents/{FEATURE_PATH}",
        f"POST {repo_api}/pulls",
    ]
    assert updated_features == [proposal["feature"]]


@pytest.mark.skipif(not getenv("TEST_MONGODB_URI"), reason="Set TEST_MONGODB_URI to run real MongoDB checks")
def test_mongodb_persists_capture_across_restarts() -> None:
    uri = getenv("TEST_MONGODB_URI", "")
    database = f"test_qa_{uuid4().hex}"
    settings = Settings(api_key=SecretStr("test-only-key"), mongodb_uri=SecretStr(uri), mongodb_database=database)
    try:
        with TestClient(create_app(settings)) as client:
            session_url, exchange_url, headers = _exercise_session(client)
            captured = client.get(exchange_url, headers=headers).json()
        with TestClient(create_app(settings)) as client:
            assert client.get(session_url, headers=headers).json()["jiraIssueKey"] == "STORE-12"
            assert client.get(exchange_url, headers=headers).json() == captured
    finally:
        with MongoClient[dict[str, object]](uri, timeoutMS=3000) as mongo:
            mongo.drop_database(database)


def test_authoring_context_pins_one_revision_and_survives_restart() -> None:
    store = MemoryRepository()
    token = SecretStr("github-test")
    settings = Settings(api_key=SecretStr("qa-test"), e2e_github_token=token)
    headers = {"X-Api-Key": "qa-test"}
    calls: list[str] = []
    commit = "d" * 40
    template = "# Standard\r\nVersion: 1.1.0\r\nŻółć\r\n"

    def github(request: Request) -> Response:
        assert request.method == "GET"
        assert request.headers["authorization"] == "Bearer github-test"
        assert "x-api-key" not in request.headers
        calls.append(request.url.path)
        prefix = f"/repos/{E2E_REPOSITORY}"
        if request.url.path == f"{prefix}/git/ref/heads/main":
            return Response(200, json={"object": {"sha": commit}})
        assert request.url.params["ref"] == commit
        path = request.url.path.removeprefix(f"{prefix}/contents/")
        raw = (template if path == "template.md" else path).encode()
        return Response(
            200,
            json={
                "type": "file",
                "path": path,
                "sha": "b" * 40,
                "encoding": "base64",
                "content": b64encode(raw).decode(),
            },
        )

    with TestClient(create_app(settings, store, github_transport=MockTransport(github))) as client:
        root = "/api/v1/sessions"
        assert client.put(f"{root}/{uuid4()}/e2e-context").status_code == 401
        assert client.put(f"{root}/{uuid4()}/e2e-context", headers=headers).status_code == 404
        execute = client.post(root, headers=headers, json={"operation": "execute"}).json()["id"]
        assert client.put(f"{root}/{execute}/e2e-context", headers=headers).status_code == 409
        assert not calls
        session = client.post(root, headers=headers, json={"operation": "author"}).json()["id"]
        url = f"{root}/{session}/e2e-context"
        forged: dict[str, object] = {"source": "e2e", "request": {}, "response": {}}
        assert client.put(f"{root}/{session}/exchanges/{uuid4()}", headers=headers, json=forged).status_code == 400
        result = client.put(url, headers=headers)
        assert result.status_code == 200, result.text
        context = result.json()
        assert context["commitSha"] == commit
        assert context["templateVersion"] == "1.1.0"
        assert context["templateSha256"] == sha256(template.encode()).hexdigest()
        assert context["files"][0]["content"] == template
        assert [f["path"] for f in context["files"]] == list(CONTEXT_PATHS)
        assert all(f["sha256"] == sha256(f["content"].encode()).hexdigest() for f in context["files"])
        assert "github-test" not in result.text
        assert client.put(url, headers=headers).json() == context
        assert len(calls) == 1 + len(CONTEXT_PATHS)
        assert len(store.exchanges) == 1

    with TestClient(
        create_app(Settings(api_key=SecretStr("qa-test"), e2e_github_token=SecretStr("")), store)
    ) as restarted:
        assert restarted.put(url, headers=headers).json() == context
        fresh = restarted.post(root, headers=headers, json={"operation": "author"}).json()["id"]
        assert restarted.put(f"{root}/{fresh}/e2e-context", headers=headers).status_code == 503


@pytest.mark.parametrize(("fault", "status"), [("missing", 503), ("encoding", 503), ("version", 503), ("large", 413)])
def test_invalid_context_is_not_saved(fault: str, status: int) -> None:
    store = MemoryRepository()
    settings = Settings(api_key=SecretStr("qa-test"), e2e_github_token=SecretStr("github-test"))
    headers = {"X-Api-Key": "qa-test"}

    def github(request: Request) -> Response:
        if request.url.path.endswith("/heads/main"):
            return Response(200, json={"object": {"sha": "a" * 40}})
        path = request.url.path.split("/contents/")[1]
        if fault == "missing" and path == CONTEXT_PATHS[-1]:
            return Response(404)
        raw = {"version": b"unknown", "large": b"x" * 262145, "encoding": b"\xff"}.get(fault, b"Version: 1.1.0")
        return Response(
            200,
            json={
                "type": "file",
                "path": path,
                "sha": "b" * 40,
                "encoding": "base64",
                "content": b64encode(raw).decode(),
            },
        )

    with TestClient(create_app(settings, store, github_transport=MockTransport(github))) as client:
        root = "/api/v1/sessions"
        session = client.post(root, headers=headers, json={"operation": "author"}).json()["id"]
        response = client.put(f"{root}/{session}/e2e-context", headers=headers)
        assert response.status_code == status, response.text
        assert not store.exchanges


def test_prepare_and_validate_functional_plan() -> None:
    store = MemoryRepository()
    settings = Settings(
        api_key=SecretStr("key"),
        ba_api_key=SecretStr("ba"),
        ba_api_url=AnyHttpUrl("https://ba.example"),
        e2e_github_token=SecretStr("github"),
    )
    headers = {"X-Api-Key": "key"}
    ba_session, run = str(uuid4()), str(uuid4())
    pin = {"baSessionId": ba_session, "baRunId": run, "draftSha256": "a" * 64}
    cite = {"sourceIds": ["contract"]}
    question = "What if the query parameter is omitted?"
    criterion = {**cite, "title": "Read", "given": "A record exists", "when": "Reading", "then": "Return it"}
    process = {
        "title": "Read profiles",
        "actors": [{"id": "user", "name": "User"}],
        "steps": [
            {**cite, "id": key, "actorId": "user", "kind": key, "label": key} for key in ("start", "task", "end")
        ],
        "transitions": [
            {**cite, "fromId": a, "toId": b, "condition": "", "kind": "main"}
            for a, b in (("start", "task"), ("task", "end"))
        ],
        "acceptanceCriteria": [
            criterion,
            {**criterion, "title": "Missing profile", "then": "Return 404", "sourceIds": ["bdd"]},
        ],
        "openQuestions": [question],
        "description": [{**cite, "text": "Look up a profile"}],
        "validationRules": [],
    }
    source = {"service": "users", "snapshotId": "s1", "title": "Users", "commitSha": "d" * 40, "bundleSha256": "e" * 64}
    sources = [
        {**source, "id": "contract", "path": "sources/openapi.json#/paths/~1customers/get"},
        {**source, "id": "bdd", "path": "bdd/read.feature"},
    ]
    state = {"status": "draft"}
    reads: list[str] = []

    def ba(request: Request) -> Response:
        assert request.url.path == f"/api/v1/sessions/{ba_session}/runs/{run}/handoff"
        reads.append(request.url.path)
        return Response(
            200,
            json={
                "id": run,
                "sessionId": ba_session,
                "status": state["status"],
                "approvedAt": "2026-01-01T00:00:00Z",
                "publishedAt": "2026-01-02T00:00:00Z",
                "draftSha256": pin["draftSha256"],
                "jiraIssue": {"key": "KAN-1"},
                "request": {"service": "users", "method": "GET", "path": "/customers"},
                "draft": {
                    "schemaVersion": 1,
                    "snapshotId": "s1",
                    "evidenceExchangeId": str(uuid4()),
                    "process": process,
                    "sources": sources,
                    "missingEvidence": [],
                    "limitations": [],
                },
            },
        )

    def github(request: Request) -> Response:
        assert request.method == "GET"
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

    app = create_app(settings, store, ba_transport=MockTransport(ba), github_transport=MockTransport(github))
    with TestClient(app) as client:
        root = "/api/v1/sessions"
        session = client.post(root, headers=headers, json={"operation": "author", "snapshotId": "s1"}).json()["id"]
        url = f"{root}/{session}/test-plans/{uuid4()}"
        assert client.put(url + "/input", json=pin).status_code == 401
        client.headers.update(headers)
        assert client.post(url + "/validate", json={}).status_code == 400
        assert client.put(url + "/input", json=pin).status_code == 409
        state["status"] = "published"
        assert client.put(url + "/input", json={**pin, "draftSha256": "0" * 64}).status_code == 409
        source_path = sources[0]["path"]
        sources[0]["path"] = "sources/openapi.json#/paths/~1wrong/get"
        assert client.put(url + "/input", json=pin).status_code == 409
        sources[0]["path"] = source_path
        result = client.put(url + "/input", json=pin)
        assert result.status_code == 200, result.text
        data = result.json()
        assert data["context"]["draft"]["process"]["openQuestions"] == [question]
        assert data["context"]["e2eCommitSha"] == "b" * 40
        count = len(reads)
        assert client.put(url + "/input", json=pin).json() == data
        assert client.put(url + "/input", json={**pin, "baRunId": str(uuid4())}).status_code == 409
        assert len(reads) == count

        scenario: dict[str, object] = {
            **criterion,
            "scenarioId": "Users_01",
            "expectedStatus": 200,
            "fixtures": ["Record"],
            "assertions": ["Check ID"],
        }
        first: dict[str, object] = {
            "criterionIndex": 0,
            "status": "partial",
            "scenarios": [scenario],
            "gaps": ["Missing audit access"],
        }
        second: dict[str, object] = {
            "criterionIndex": 1,
            "status": "blocked",
            "scenarios": [],
            "gaps": ["Needs isolated data"],
        }
        plan: dict[str, object] = {"inputSha256": data["inputSha256"], "criteria": [first, second]}
        check = url + "/validate"
        ok = client.post(check, json=plan)
        assert ok.status_code == 200, ok.text
        assert ok.json()["blocked"] == ok.json()["partial"] == 1
        assert client.post(check, json=plan).json() == ok.json()
        assert client.post(check, json={**plan, "inputSha256": "0" * 64}).status_code == 409
        for items in (
            [first],
            [first, first],
            [{**first, "scenarios": [scenario, scenario]}, second],
            [{**first, "scenarios": [{**scenario, "sourceIds": ["bdd"]}]}, second],
        ):
            assert client.post(check, json={**plan, "criteria": items}).status_code == 409
        assert (
            client.post(check, json={**plan, "criteria": [first, {**second, "gaps": list[str]()}]}).status_code == 400
        )
        assert len(store.exchanges) == 2

        assert client.put(url, json=pin).status_code == 503

    calls: list[str] = []

    def foundry(request: Request) -> Response:
        assert (
            request.url.path
            == "/api/projects/dev/agents/ecommerce-quality-assurance-hosted/endpoint/protocols/openai/responses"
        )
        assert request.url.params["api-version"] == "v1"
        assert request.headers["authorization"] == "Bearer test-only"
        assert request.headers["x-agent-version-override"] == "3"
        assert request.headers["x-client-run-id"] == url.split("/")[-1]
        assert "x-api-key" not in request.headers
        body = loads(request.content)
        assert not body["store"] and not body["stream"]
        payload = loads(body["input"])
        assert payload["preparedInput"] == data
        assert payload["authoringContext"]
        calls.append(request.url.path)
        if len(calls) == 1:
            return Response(429, text="internal upstream details")
        candidate = plan if len(calls) > 2 else {**plan, "inputSha256": "0" * 64}
        return Response(
            200,
            json={
                "status": "completed",
                "output": [
                    {
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": dumps(candidate)}],
                    }
                ],
            },
        )

    configured = settings.model_copy(
        update={
            "foundry_project_endpoint": "https://qa.services.ai.azure.com/api/projects/dev",
            "foundry_agent_version": "3",
        }
    )
    with TestClient(
        create_app(
            configured,
            store,
            ba_transport=MockTransport(ba),
            github_transport=MockTransport(github),
            foundry_transport=MockTransport(foundry),
            foundry_token=lambda: "test-only",
        )
    ) as client:
        assert client.put(url, json=pin).status_code == 401
        client.headers.update(headers)
        unavailable = client.put(url, json=pin)
        assert unavailable.status_code == 503 and "internal upstream details" not in unavailable.text
        assert client.put(url, json=pin).status_code == 502
        assert client.get(url).status_code == 404
        generated = client.put(url, json=pin)
        assert generated.status_code == 200, generated.text
        assert generated.json() == {"plan": plan, "receipt": ok.json(), "agentVersion": "3"}
        assert client.put(url, json=pin).json() == generated.json()
        assert client.get(url).json() == generated.json()
        assert client.put(url, json={**pin, "baRunId": str(uuid4())}).status_code == 409
        assert len(calls) == 3


def test_require_pinned_foundry_project_and_version() -> None:
    with pytest.raises(ValueError):
        Settings(foundry_agent_version="1")
    with pytest.raises(ValueError):
        Settings(
            foundry_agent_version="latest", foundry_project_endpoint="https://qa.services.ai.azure.com/api/projects/dev"
        )
    with pytest.raises(ValueError):
        Settings(foundry_agent_version="1", foundry_project_endpoint="https://example.org/api/projects/dev")
