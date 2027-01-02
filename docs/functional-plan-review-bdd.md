# QA Functional Test Plan Review & Deterministic BDD Generation

**Proposed SDD · QA-01 → QA-02 → QA-03 · QA API only**

A reviewer can accept a specific saved design, preview the exact Products feature and trace every check back to its evidence. Approval covers the design including its recorded limitations. Publication, execution and any claim of passing coverage require separate decisions and evidence.

## Boundaries and inputs

Start with an existing author session and [saved generated plan](../README.md#generate-a-functional-plan-for-review). Use the same validated read as [GenerationService](../src/ecommerce_store_qa/application/generation.py) plus the pinned [technical evidence](technical-evidence.md). Require PlanningInputV2 and FunctionalPlanV2, profile products.browse.v1, Products GET /mobile-phones and a supported template digest. Agent release numbers are independent of planningVersion.

Recompute input and plan hashes using existing canonical serializers, revalidate the receipt, semantic checks, BA and technical bindings, session ownership, Jira and snapshot pins before accepting a decision or serving a preview. A validated candidate without a persisted generated plan is insufficient. Never regenerate, follow evidence URLs, resolve a moving branch or read current catalogue data during these operations.

Keep v1 reads, generation, storefront UI rendering, e2e-proposals and its pull-request flow unchanged. No Foundry calls, agent changes, GitHub writes, Jira updates, fixture setup, runner dispatch or infrastructure changes in these three tasks.

All paths below extend `/api/v1/sessions/{sessionId}/test-plans/{planId}`. Use strict camelCase DTOs, reject unknown properties and scope all lookups by session and plan. Digests are lowercase SHA-256 hex strings of length 64.

## QA-01 · Human review and approval

**Decision proposed for review.** Retain X-Api-Key for internal access. Additionally require a verified delegated human token for review writes. Validate signature against configured trusted keys, issuer, audience, tenant, lifetime, delegated scope and reviewer authorization for this session. Derive identity from issuer and subject. Reject app-only tokens, client identity fields and unsigned forwarding headers. Fail closed if no verifier is configured. Agree the issuer, audience and role/scope mapping before enabling writes on DEV. Restrict review and preview access to authorized readers of the session. Limit raw reviewer identity and comments to review readers.

| Operation | Contract |
| --- | --- |
| GET /review | 200 with state, revision, inputSha256, planSha256, coverage counts, gaps, questions and chronological decisions. An unreviewed saved plan returns pending, revision 0 and an empty history. |
| PUT /review | Require decisionId (UUID), expectedRevision (integer), inputSha256, planSha256, decision and optional comment. Return 200 with immutable decision receipt and resulting revision. |

Example request using synthetic pins, abbreviated only in this document.

```json
{
  "decisionId": "00000000-0000-4000-8000-000000000001",
  "expectedRevision": 0,
  "inputSha256": "<saved input digest>",
  "planSha256": "<saved plan digest>",
  "decision": "approve",
  "comment": "Accept the design with the listed fixture and observation gaps."
}
```

- From pending, approve → approved, reject → rejected, request_changes → changes_requested. Require a nonblank comment for rejection, changes requested or approval with any gaps, open questions or missing fixtures. Trim outer whitespace, cap at 2,000 characters, treat as plain text. Show all criteria and limitations before review. No automatic decision from coverage counts.
- Decisions are terminal for this immutable plan. Corrections use a new planId and fresh review, even when the input is unchanged. The old decision remains historical. No implicit carry-over. A later publication gate must check supersession separately.
- Store an append-only receipt with scoped IDs, both digests, decision, normalized comment, verified reviewer, server UTC time and revision 1. Enforce one winning decision by atomic insert with a unique sessionId/planId key in Mongo and equivalent synchronization in memory. Compare the winner after a collision. Same decisionId, reviewer and normalized request including original revision replay the identical receipt before checking stale revision. Any other competing write returns 409. Never overwrite the saved plan.

**Acceptance.** Exercise HTTP and both repositories with pending, three outcomes, invalid comments, missing or spoofed identity, wrong session, changed pins, replay after restart and simultaneous conflicting decisions. Exactly one winner survives. Rejected and changes_requested plans cannot produce previews. Approval leaves every status, gap and readiness value unchanged.

## QA-02 · Pure feature renderer

Implement a pure application function over the revalidated approved input, plan and pinned renderer profile. No public generation endpoint in this task. Return feature bytes and a mapping of scenario/check indices to output lines. Use a separate Products renderer alongside the existing UI template.

Pin [E2E template 1.1.0](https://github.com/MichalBoczula/ECommerceStore.E2E/blob/db3cb909e42c214a2b4d860755da515e2807cda0/template.md), [Users example](https://github.com/MichalBoczula/ECommerceStore.E2E/blob/db3cb909e42c214a2b4d860755da515e2807cda0/features/users/customer-profiles.feature), [steps](https://github.com/MichalBoczula/ECommerceStore.E2E/blob/db3cb909e42c214a2b4d860755da515e2807cda0/steps/api.steps.js) and [comparison semantics](https://github.com/MichalBoczula/ECommerceStore.E2E/blob/db3cb909e42c214a2b4d860755da515e2807cda0/support/api-checks.js). Record supported commit, template version and digest in a reviewed local allowlist. Unknown combinations require compatibility review.

1. Target `features/products/browse-mobile-phones.feature`. Sort by numeric criterionIndex then ordinal ASCII scenarioId. Render proposed and partial scenarios. Retain blocked criteria only in the manifest. Preserve separate IDs for distinct evidence-bound variants even with identical response shapes. Reject duplicate or incompatible IDs instead of renaming. Require the `E2E_Products_<Behavior>_<NN>` convention with alphanumeric behavior and two decimal digits.
2. Use fixed header, story label and request description as below. Preserve validated single-line scenario titles. Construct the relative path solely from the validated int32 amount in decimal. No GET body. Never inject raw Given/When/Then prose, fixture instructions or evidence into steps. Record fixture text in the manifest. Include the preview warning for every preview.
3. For each [structured check](../src/ecommerce_store_qa/application/contracts_v2.py) emit exactly one table row in saved order. Preserve field and operator. Use canonical expectedJson for equals, length, max-length and sequence. For uuid and non-empty emit an empty cell after validating the JSON null sentinel. Keep JSON strings quoted, array order and JSON Pointer escapes intact. Display assertions are derived and never parsed into steps.
4. Escape backslashes before pipes in table cells. Reject control characters in single-line fields, runner substitution tokens, multiline titles and Gherkin outline placeholders. Verify parsed cells recover original values. Fail the complete render on any unsupported construct or silently lossy conversion.
5. Freeze layout below for rendererVersion 1, UTF-8 without BOM, LF, no trailing spaces, one blank line between scenarios and one terminal newline. Compute featureSha256 over exact bytes. Exclude runtime metadata, timestamps and reviewer details. Version any byte-changing rendering rule.

Synthetic one-scenario golden example for a fixture-dependent design

```gherkin
# Preview only. Fixture and execution gates apply.
@api @products @allure.label.epic:Products @allure.label.feature:Browse_mobile_phones
Feature: Browse mobile phones
  Consumers request a catalogue page by amount.

  @allure.label.story:Browse @allure.label.scenarioId:E2E_Products_EmptyCatalogue_01
  Scenario: Return an empty list for an empty catalogue
    Given an API request
      | Description | Method | Path |
      | Browse mobile phones | GET | /mobile-phones?amount=3 |
    When I send the API request
    Then the API response matches
      | Field | Check | Expected |
      | status | equals | 200 |
      | mediaType | equals | "application/json" |
      | body | equals | [] |
```

**Acceptance.** Golden byte and hash tests cover repeated rendering across processes, reordered object keys, negative and zero amounts, all six operators, nested sequence JSON, Unicode, pipes, backslashes, malicious titles and placeholders. Parse with the pinned Gherkin tooling and verify step matches and table semantics offline. Mutate each expected outcome independently to demonstrate a failing comparison. No Products network calls.

Expected featureSha256 for the example including the final LF is `439d2dbc9431fd9e709e1c37ca7368e885852204e21a04de1d523333b8e0c8d3`.

## QA-03 · BDD preview and traceability

| Operation | Contract |
| --- | --- |
| PUT /bdd-preview | Require decisionId, inputSha256, planSha256 and rendererVersion (integer 1). Resolve approval server-side. On success return 200 with the saved envelope. |
| GET /bdd-preview | Return 200 with the identical saved envelope after integrity checks. Never create a missing preview as a side effect. |

Envelope fields are featurePath, featureText, featureSha256, manifest, manifestSha256 and createdAt (server UTC). The manifest contains the feature digest. Hash only the manifest object using canonical sorted-key compact ASCII JSON with finite numbers. Keep createdAt and manifestSha256 outside it. Use one atomic insert per sessionId/planId, separate from the plan and decision. Reuse an identical winner on retries and concurrent calls. A different renderer or pins require a new plan and review. Reads verify approval, recompute both digests, compare the pinned renderer output and trace mapping and fail closed on corruption. Do not repair records during reads.

### Manifest v1

| Scope | Required information |
| --- | --- |
| Root | schemaVersion, sessionId, planId, jiraIssueKey, baSessionId, baRunId, draftSha256, snapshotId, evidence exchangeId, profile, evidence version, e2eCommitSha, templateVersion, templateSha256, agentVersion, planningVersion, inputSha256, planSha256, decisionId, rendererVersion, featurePath, featureSha256, openQuestions and evidence gaps |
| Criterion | criterionIndex, title, sourceIds from BA, status, gaps and ordered scenarios, including an empty array for blocked criteria |
| Scenario | scenarioId, amount, expectedStatus, BA sourceIds, technicalSourceIds, matched historical and BDD case references, fixtures, readiness, blockers, scenario line and checks |
| Check | zero-based checkIndex, field, check, expectedJson and one-based feature row number. Inherit scope from owning scenario. Do not claim finer source attribution without evidence. |

Use indices into immutable evidence arrays for case references. Preserve ordered source lists. Carry the historical example amount separately from the planned amount. Never present past Allure as a fresh run. Preserve existing evidence and plan gaps independently. A missing fixture is a blocker even with zero evidence gaps. Expose executionAuthorized=false and publicationAuthorized=false unconditionally. No download-to-run action, generated step definitions or automatic publication. A preview comment alone cannot prevent execution. Keep the artifact out of runner discovery.

**Acceptance.** HTTP integration tests cover first write, replay, concurrent writes, restart, missing preview, cross-session access, approval mismatch, stale version, corrupted bytes or links and no calls to external systems. Verify one-to-one mapping from every rendered row to the saved check and exact coverage of all criterion indices. Reject ambiguous source matches. A plan with no scenarios returns a typed error and remains reviewable.

## Failure contract

Follow existing Problem Details and [diagnostics](planning-errors.md). Proposed codes below supplement existing authentication and validation errors. Include traceId, safe actionable detail and applicable criterionIndex, scenarioId or checkIndex. Never log tokens, raw features, review comments, prompts or evidence payloads.

| HTTP | Code or category | Next action |
| --- | --- | --- |
| 401 / 403 | authentication required / forbidden | Supply verified credentials or obtain the required permission. |
| 404 | plan or preview missing in authorized scope | Check session and plan, then explicitly prepare any missing artifact. |
| 409 | review_conflict, approval_required, preview_conflict | Reload saved pins and decision. Create a successor for corrections. |
| 422 | unsupported_plan, unsupported_template, invalid_review, unrenderable_check, no_scenarios | Correct the request or resolve the identified compatibility gap. |
| 500 | artifact_integrity_failed | Stop and investigate stored lineage using traceId. |
| 503 | review_identity_unavailable or repository unavailable | Restore verifier or storage before retrying with identical IDs. |

## KAN-70 regression and delivery gates

Build a synthetic four-criterion fixture from the same shapes. Exclude live identifiers, secrets and raw DEV exchanges. These counts describe the reference fixture only.

| Index | Design | Expected preview | Unresolved dependency |
| --- | --- | --- | --- |
| 0 | proposed, amount 3 | 200, JSON, length 3, exact name/ID/main-photo sequence, 4 checks | Isolated active and inactive records, duplicate names and deterministic photos. Historical amount 2 stays in provenance. |
| 1 | proposed, amount 3 | 200, JSON, empty array, 3 checks | Isolated empty catalogue. Never clear shared data. |
| 2 | partial | Separate -1 and 0 variants, 400 validation problems, 9 checks each | Independent catalogue and history observations. Preserve both gaps. |
| 3 | blocked | Zero scenarios, preserve three gaps | Controlled repository failure and both state observers for safe 500 verification. |

Expected totals are 2 proposed, 1 partial, 1 blocked, 4 requires_fixture scenarios, 25 checks and 25 derived assertions. Missing, noninteger and out-of-int32 amounts remain unresolved. Never infer additional outcomes. A 400 response alone cannot establish unchanged data.

Ship three independent implementation PRs in order. QA-01 delivers authenticated decisions and persistence. QA-02 delivers the pure renderer and offline compatibility tests. QA-03 wires preview storage, traceability and HTTP tests. Each must preserve existing tests, add its acceptance cases and update API documentation. Run the existing QA CI suite including Mongo integration. After explicit DEV authorization, have a human inspect the saved receipt and decide. Only after approval compare PUT and GET preview digests and audit the 25 mapped rows. Fixture isolation, execution readiness, publication approval, CI execution and fresh Allure evidence remain follow-up work.
