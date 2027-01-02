# Planning error audit

## What an operator can determine

A Foundry HTTP 200 can contain a failed Responses object. On a planning PUT, read
`code`, then the `qaPlanner` entries in `errors`. Use the zero-based `criterionIndex`
against the pinned BA draft. Use `traceId` to find the corresponding API error log.
The plan UUID links attempts across processes. It can repeat, so also check UTC time.
The API creates a fresh error ID in [errors.py](../src/ecommerce_store_qa/api/errors.py).
It is not a distributed trace ID shared with the agent.

The [Foundry adapter](../src/ecommerce_store_qa/infrastructure/foundry.py) accepts
`qa_binding_reason` only with `qa_error_code=plan_mismatch` and an explicitly supported
rule and reason pair. The [message catalog](../src/ecommerce_store_qa/application/binding_diagnostics.py)
is the allowlist. It supplies fixed explanations without reflecting arbitrary provider text.
For example, a failed response with `historical_variant`, index 0 and `wrong_history` produces
HTTP 502, code `agent_invalid_response`, and the following detail.

    Criterion 0. The citations do not match the historical Allure result. Check the recorded BDD amount and status. stage=agent cause=plan_mismatch foundryHttp=200 status=failed rule=historical_variant criterionIndex=0 bindingReason=wrong_history

With only `historical_variant`, the specific cause is unknown. A duplicate citation and
a mismatch are different diagnoses. Never infer one from the rule alone. A historical
Allure pass does not prove a new test ran. For a positive page, use the example's recorded
amount when tracing the historical link, even when the new fixture uses a different limit.

## Remaining gaps and proposed changes

| Priority | Observed behavior | Proposed change and acceptance test |
| --- | --- | --- |
| 1 | [GenerationService](../src/ecommerce_store_qa/application/generation.py) wraps local validation as 502 with a rule and index when known. [Direct validation](../src/ecommerce_store_qa/application/planning_service.py) returns 409. Neither path supplies an agent reason. | Give local validators their own typed reasons and share the message catalog. Submit the same corrupted fixture through both paths and assert matching explanations while preserving 409 vs 502 and the true stage. |
| 1 | Invalid input, JSON/schema errors and generic ValueError paths can lose field context. A missing evidence pair can fail input validation before binding runs. | Emit a bounded field path from known schema segments and numeric indices, plus a stable violation code. Verify malformed input, unknown keys, duplicate IDs and stale pins without exposing values, dynamic keys or model text. |
| 2 | Remaining rules and model failures still rely on technical labels. A 502 alone cannot distinguish incomplete output, refusal, provider failure and plan mismatch. | Map stage, cause and optional rule to a localized summary, action and retry guidance. Test truncation, filtering, 429, timeout and pin mismatch separately. Avoid automatic paid retries. |
| 2 | An error trace ID is minted after the upstream call. The same plan can have multiple attempts. | Propagate a per-attempt ID before calling Foundry and log it with plan ID and agent version. Test two attempts against the same plan and verify distinct IDs across both services. |
| 3 | Clients receive both prose and machine fields in detail. Independent releases may introduce unknown reasons. | Use structured fields for UI decisions. Add shared contract fixtures covering every emitted pair, legacy omissions and unknown values. Keep a safe generic fallback and test for disclosure in logs and HTTP output. |

For a saved input, inspect the exchange before considering a new model call. Use
`POST /api/v1/sessions/{session_id}/test-plans/{plan_id}/validate` to check a candidate
offline from the model when the plan document is available. The endpoint does not generate
or persist a plan. The API cannot reconstruct discarded agent output.

## Verification

Run the HTTP tests in [test_technical_evidence.py](../tests/test_technical_evidence.py).
They exercise both successful and unsuccessful upstream HTTP envelopes, unsafe metadata,
trace correlation and the absence of a generated plan after rejection. Hosted binding
itself is covered by the [agent regression](https://github.com/MichalBoczula/ECommerceStore.QA.Agent/blob/main/tests/test_binding.py).
