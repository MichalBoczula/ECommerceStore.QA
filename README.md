# ECommerceStore.QA

Foundation for authoring and executing QA scenarios from a versioned business process.

## Run locally

```sh
QA_API_KEY=local-dev-key docker compose up --build
```

Swagger is at `http://localhost:8081/swagger`. Session routes require `X-Api-Key`.
Compose creates a MongoDB volume. To run the API against an existing MongoDB,
set `QA_API_KEY`, `QA_MONGODB_URI`, and optionally `QA_MONGODB_DATABASE`
before running `uv run --locked uvicorn ecommerce_store_qa.main:app --port 8081`.

| Endpoint | Purpose |
| --- | --- |
| `GET /health/live` | Process probe |
| `GET /health/ready` | MongoDB connectivity probe |
| `POST /api/v1/sessions` | Register a session and optionally pin `jiraIssueKey` and `snapshotId` |
| `GET /api/v1/sessions/{id}` | Read session metadata |
| `PUT /api/v1/sessions/{id}/exchanges/{exchangeId}` | Record an immutable request/response pair |
| `GET /api/v1/sessions/{id}/exchanges/{exchangeId}` | Read the recorded pair |

Create a session with `{"operation":"author","jiraIssueKey":"STORE-12","snapshotId":"snapshot-1"}`.
Capture JSON with `source` (`agent`, `jira`, or `rag`), `request`, `response`
and optional `model`. Use a distinct UUID per exchange and reuse it when retrying
the same write. A different payload for the same session and exchange IDs returns
`409`. The combined canonical JSON limit is 256 KiB. Clients supply reviewed,
redacted payloads before capture. Request headers are outside the evidence contract.

## Pin the functional API authoring context

Create an `author` session, then send the following request without a body.

```http
PUT /api/v1/sessions/{sessionId}/e2e-context
X-Api-Key: <QA_API_KEY>
```

The first successful request resolves the E2E main branch once using `QA_E2E_GITHUB_TOKEN` with Contents read access. It reads seven UTF-8 files at the returned commit. These are the [standard](https://github.com/MichalBoczula/ECommerceStore.E2E/blob/main/template.md), API starter, executable Users examples, shared API steps, assertion helpers, service registry and Playwright config.

The response contains `repository`, `commitSha`, `templateVersion`, `templateSha256` and `files`. Each file carries its path, exact text and SHA-256 of the original bytes. QA stores one immutable exchange per session. Repeat the PUT to recover it without GitHub access. Start a new session to pick up a newer revision.

Execute sessions return 409. An unavailable or malformed source returns 503 and the 256 KiB exchange limit returns 413. No partial context is saved. The server reserves the `e2e` exchange source. Keep repository content within the authorized review boundary and treat it as data.

This endpoint prepares functional API inputs only. It does not call a model, publish changes or modify the existing storefront proposal flow.

## Prepare and validate a functional test plan

Use an authenticated `author` session. Choose one new plan UUID and keep it for retries. Supply the published BA identifiers and the SHA-256 recorded at approval.

```http
PUT /api/v1/sessions/{sessionId}/test-plans/{planId}/input
X-Api-Key: <QA_API_KEY>
Content-Type: application/json

{"baSessionId":"<BA session UUID>","baRunId":"<BA run UUID>","draftSha256":"<approved BA digest>"}
```

QA checks the BA publication, session pins, operation-specific OpenAPI reference, process references and citations. It pins the E2E context automatically. The response includes `inputSha256` and `context` with the operation, process, all criteria, evidence locators, limitations, open questions and E2E revision. Use the same session's `e2e-context` endpoint for the seven files. A retry returns the saved input. Changed input under the same plan ID returns 409. The server reserves the `planning` exchange source.

### Prepare enriched input for Products

For Products `GET /mobile-phones`, choose a **new plan UUID** in the same author session
to keep the E2E revision unchanged. PUT the following body to the same `/input` endpoint
after replacing the three BA pins.

```json
{
  "baSessionId": "<BA session UUID>",
  "baRunId": "<BA run UUID>",
  "draftSha256": "<approved BA digest>",
  "planningVersion": 2
}
```

Omit `planningVersion` for the original v1 contract. Only the integer 2 selects v2.
QA reads the approved draft's captured exchange from BA and adds
`context.planningVersion` and [`context.technicalEvidence`](docs/technical-evidence.md).
The three pins in `context.ba` stay unchanged. The digest covers the entire canonical
context, including the projection. No model runs during preparation.

Repeat the same PUT to recover the saved input without BA or GitHub. GET
`/api/v1/sessions/{sessionId}/exchanges/{planId}` reads the saved request and context.
Changing versions or BA pins under the same plan ID returns 409. Invalid version
values or extra client-supplied evidence return 400. An unsupported operation or
inconsistent evidence returns 409. The projection limit is 64 KiB and the combined
planning exchange limit is 256 KiB. Exceeding either returns 413.

### Validate a v2 candidate

POST the complete plan to the same `/validate` route as v1. Include integer
`planningVersion: 2` and the saved input digest. Each scenario adds int32
`amount`, `technicalSourceIds`, `readiness` and ordered `checks`. Each check
contains `field`, `check` and a JSON value encoded as text in `expectedJson`.
The API recomputes display assertions as these three fields joined by single
spaces with canonical JSON. It independently verifies the response schema,
ordered UUID and photo rows, exact rejection variants, BDD table facts and
fixture requirements. Ambiguous cases require gaps. Review fixture isolation,
database ordering and narrative claims separately.

Validation returns 409 for mismatched versions, digests, citations, display text
or semantic checks. It never writes a plan. The generation and GET routes apply
the same rules. GET also verifies the saved receipt. Only new v2 generation
requires `QA_PLANNING_V2_AGENT_VERSION` to equal the tested
`QA_FOUNDRY_AGENT_VERSION`. Leave the former unset until promotion. A missing
or different pin returns 503 after input preparation. Saved plans remain
readable with generation disabled. Agent validation failures
(`metadata.qa_error_code` of `plan_mismatch` or `invalid_schema`) return 502
without persisting a candidate. Unknown HTTP failures return 503.

### Validate a v1 candidate

Submit a candidate to the following validation endpoint. The example assumes a single criterion whose only scenario requires an unavailable fixture.

```http
POST /api/v1/sessions/{sessionId}/test-plans/{planId}/validate
X-Api-Key: <QA_API_KEY>
Content-Type: application/json

{
  "inputSha256": "<digest returned by input>",
  "criteria": [
    {"criterionIndex": 0, "status": "blocked", "scenarios": [], "gaps": ["Isolated empty catalogue required"]}
  ]
}
```

Include each zero-based criterion index exactly once. A proposed criterion requires scenarios and no gaps. Partial coverage requires both. A blocked criterion requires gaps and no scenarios. Each scenario supplies a unique `scenarioId`, title, `sourceIds` drawn from that criterion, given, when, then, fixtures, numeric `expectedStatus` and observable assertions. See Swagger for the full schema.

A successful check returns the input and candidate digests plus counts by status. Structural errors return 400. A stale digest, missing criterion, duplicate scenario ID or unrelated citation returns 409. This check is stateless and cannot establish semantic correctness or execution. No model invocation, approval, test execution or publication occurs.

## Generate a functional plan for review

Enable generation after smoke-testing the [QA Hosted Agent](https://github.com/MichalBoczula/ECommerceStore.QA.Agent).
Set `QA_FOUNDRY_PROJECT_ENDPOINT` to the Azure AI project URL ending in
`/api/projects/<project>` and `QA_FOUNDRY_AGENT_VERSION` to the tested positive integer.
The name defaults to `ecommerce-quality-assurance-hosted`. Grant the QA API managed identity
permission to invoke the agent. Leave both settings unset to keep generation disabled.

In an author session, send `PUT /api/v1/sessions/{sessionId}/test-plans/{planId}`
with a fresh plan UUID and the same JSON as the input endpoint
(`baSessionId`, `baRunId`, `draftSha256` and, for v2 only, `planningVersion: 2`). QA pins the published BA process
and E2E context, sends both to the versioned agent and checks the returned
plan against the saved input. Review `plan`, `receipt` and `agentVersion`.
Partial and blocked criteria need attention. Validation does not approve a plan,
create a pull request or execute tests.

Use GET on the same path to read the saved result. After success an identical PUT
reuses it. Concurrent first attempts may both invoke the model and share the first
saved result. Changed BA pins conflict (409). Invalid model responses (502)
and unavailable generation (503) can be retried with the same pins.

See the proposed [functional plan review and deterministic BDD design](docs/functional-plan-review-bdd.md)
for QA-01 through QA-03. These review and preview routes are planned.

## Author a storefront BDD test

The first journey opens a phone from the catalog and verifies its details.
It uses the checked-in JavaScript steps in [ECommerceStore.E2E](https://github.com/MichalBoczula/ECommerceStore.E2E).
The E2E default branch needs the starter suite before QA can publish proposals.
QA renders Gherkin from a fixed template and the published BA handoff for this journey.

| QA environment setting | Purpose |
| --- | --- |
| `QA_BA_API_URL` | Base URL of the BA API |
| `QA_BA_API_KEY` | BA API key for reading the approved handoff |
| `QA_E2E_GITHUB_TOKEN` | GitHub token with Contents and Pull requests write access scoped to `ECommerceStore.E2E` |

Create an `author` session as above. Select the criterion describing the catalog
to phone details journey in a published BA handoff for Products `GET /mobile-phones`
or `GET /mobile-phones/{id}`. `criterionIndex` is zero-based. Use a new UUID for the
proposal and reuse that UUID when retrying the same request.

```http
PUT /api/v1/sessions/{sessionId}/e2e-proposals/{proposalId}
X-Api-Key: <QA_API_KEY>
Content-Type: application/json

{"baSessionId":"<BA session UUID>","baRunId":"<BA run UUID>","criterionIndex":0}
```

Review the returned Gherkin and the criterion, source commits and snapshot under
`provenance`. Submit the returned `featureSha256` to open the pull request.

```http
PUT /api/v1/sessions/{sessionId}/e2e-proposals/{proposalId}/pull-request
X-Api-Key: <QA_API_KEY>
Content-Type: application/json

{"featureSha256":"<reviewed SHA-256>"}
```

The response contains the PR URL or the current feature URL when the same
proposal is already on `main`. GitHub Actions in E2E validates the Gherkin and
runs the browser against the test URL configured in that repository.

## Verification

Use Python from `.python-version` and uv from `pyproject.toml`.
Run `bash scripts/ci.sh` for locked install, format, lint, typing, API tests
and the wheel build. Set `TEST_MONGODB_URI` to run the database-backed restart test.
CI supplies a MongoDB service and builds the Docker image.
Pushes and manual runs on `main` publish the verified image to Docker Hub.
Use the digest in the `image-reference` artifact for deployment.

See [low-level design](docs/lld.md).


### Investigating a failed planning PUT

Read Problem Details directly in the HTTP response. The existing 502 and 503 codes remain stable.
For example, a rejected plan can include
`stage=agent cause=plan_mismatch foundryHttp=200 status=failed rule=ordered_fixture criterionIndex=0`.
Use the zero-based index to locate the acceptance criterion. For `model_incomplete`, check
`reason` for `max_output_tokens` or `content_filter`. A failure at `api_validation` means that
the independent API validator rejected the returned plan. An absent cause from upstream cannot
be reconstructed. Check the stage before retrying.

In PowerShell use `$_.ErrorDetails.Message | ConvertFrom-Json | Select-Object traceId, detail, errors`
inside the catch block. Each diagnostic also appears as a name/message pair under entity
`qaPlanner`. Match `traceId` to the `qa.plan.failed` console event for this attempt and
`planId` to the hosted agent logs across attempts. No raw model output, exception messages,
unknown metadata or prompts are forwarded by this diagnostic path.

### Evidence binding failures

For a known agent `plan_mismatch` rule and `qa_binding_reason` combination the API starts
`detail` with a safe explanation and a check to perform. The diagnostic suffix, console
event and `errors` entries include `bindingReason`. An absent or unrecognized reason
keeps the previous generic response. See the [planning error audit](docs/planning-errors.md).
