from asyncio import timeout, to_thread
from collections.abc import Callable
from re import fullmatch
from uuid import UUID

from azure.core.exceptions import AzureError
from httpx2 import AsyncClient, RequestError
from opentelemetry.trace import get_tracer
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator
from pydantic import BaseModel, JsonValue, TypeAdapter

from ecommerce_store_qa.application.authoring_context import AuthoringContext
from ecommerce_store_qa.application.binding_diagnostics import binding_message
from ecommerce_store_qa.application.contracts_v2 import FunctionalPlanV2, parse_unique_json
from ecommerce_store_qa.application.evidence_models import PlanningInputV2
from ecommerce_store_qa.application.generation import AgentResponseError, AgentUnavailableError
from ecommerce_store_qa.application.planning_models import FunctionalPlan
from ecommerce_store_qa.application.planning_service import PreparedInput
from ecommerce_store_qa.application.session_service import canonical_json

_RULES = {
    "amount_coverage",
    "blocked_required",
    "case_coverage",
    "case_variant",
    "duplicate_check",
    "empty_body",
    "failure_gap",
    "fixture_required",
    "historical_variant",
    "item_check",
    "item_pointer",
    "length_type",
    "missing_response",
    "ordered_fixture",
    "page_length",
    "problem_count",
    "problem_schema",
    "problem_value",
    "request_amount",
    "response_contract",
    "sequence_schema",
    "sequence_shape",
    "technical_variant",
    "tie_order",
    "unsupported_problem_check",
}
_CODES = {
    "invalid_input",
    "invalid_schema",
    "model_connection_error",
    "model_failed",
    "model_http_error",
    "model_incomplete",
    "model_refused",
    "model_timeout",
    "model_unavailable",
    "plan_mismatch",
}
_KINDS = {
    "extra_forbidden",
    "int_type",
    "invalid_json",
    "json_invalid",
    "literal_error",
    "missing",
    "string_type",
    "too_long",
    "too_short",
    "value_error",
}
_JSON = TypeAdapter(JsonValue)


def _diagnose(content: bytes, status: int) -> tuple[str, dict[str, str]]:
    fields = {"foundryHttp": str(status)}
    try:
        body = _JSON.validate_json(content)
    except ValueError, RecursionError:
        return "invalid_envelope", fields
    if not isinstance(body, dict):
        return "invalid_envelope", fields
    state = body.get("status")
    if state in ("completed", "failed", "incomplete", "queued", "in_progress", "cancelled"):
        fields["status"] = str(state)
    if state == "incomplete" and 200 <= status < 300:
        details = body.get("incomplete_details")
        reason = details.get("reason") if isinstance(details, dict) else None
        if reason in ("max_output_tokens", "content_filter"):
            fields["reason"] = str(reason)
        return "model_incomplete", fields
    metadata = body.get("metadata")
    if isinstance(metadata, dict):
        code = metadata.get("qa_error_code")
        if isinstance(code, str) and code in _CODES:
            rule, index = metadata.get("qa_rule"), metadata.get("qa_criterion_index")
            if code == "plan_mismatch" and isinstance(rule, str) and rule in _RULES:
                fields["rule"] = rule
                if isinstance(index, str) and fullmatch(r"[0-9]{1,5}", index):
                    fields["criterionIndex"] = index
                reason = metadata.get("qa_binding_reason")
                if isinstance(reason, str) and binding_message(rule, reason):
                    fields["bindingReason"] = reason
            kind = metadata.get("qa_validation_kind")
            if code == "invalid_schema" and isinstance(kind, str) and kind in _KINDS:
                fields["validationKind"] = kind
            http = metadata.get("qa_provider_status")
            if code == "model_http_error" and isinstance(http, str) and fullmatch("[45][0-9]{2}", http):
                fields["providerHttp"] = http
            return code, fields
    return "unexpected_status" if state else "invalid_envelope", fields


class _Part(BaseModel):
    type: str
    text: str | None = None


class _Item(BaseModel):
    type: str
    role: str | None = None
    content: list[_Part] | None = None


class _Response(BaseModel):
    status: str
    output: list[_Item]


class FoundryPlanner:
    def __init__(self, client: AsyncClient, token: Callable[[], str], name: str, version: str) -> None:
        self.client = client
        self.token = token
        self.name = name
        self.version = version

    async def generate(
        self, plan_id: UUID, prepared: PreparedInput, context: AuthoringContext
    ) -> FunctionalPlanV2 | FunctionalPlan:
        payload = canonical_json(
            {
                "preparedInput": prepared.model_dump(mode="json", by_alias=True),
                "authoringContext": context.model_dump(mode="json", by_alias=True),
            }
        )
        with get_tracer(__name__).start_as_current_span(
            "qa.hosted_agent", record_exception=False, set_status_on_exception=False
        ) as span:
            span.set_attribute("qa.agent_version", self.version)
            span.set_attribute("qa.plan_id", str(plan_id))
            span.set_attribute("qa.planning_version", 2 if isinstance(prepared.context, PlanningInputV2) else 1)
            span.set_attribute("qa.envelope_bytes", len(payload.encode()))
            try:
                async with timeout(130):
                    headers = {
                        "Authorization": f"Bearer {await to_thread(self.token)}",
                        "x-agent-version-override": self.version,
                        "x-client-run-id": str(plan_id),
                    }
                    TraceContextTextMapPropagator().inject(headers)
                    response = await self.client.post(
                        f"agents/{self.name}/endpoint/protocols/openai/responses",
                        params={"api-version": "v1"},
                        headers=headers,
                        json={"input": payload, "store": False, "stream": False},
                    )
            except TimeoutError:
                raise AgentUnavailableError("transport", "timeout") from None
            except AzureError, RequestError:
                raise AgentUnavailableError("transport", "request_failed") from None
            span.set_attribute("http.response.status_code", response.status_code)
            if not response.is_success:
                code, fields = _diagnose(response.content, response.status_code)
                if code in ("plan_mismatch", "invalid_schema"):
                    raise AgentResponseError("agent", code, **fields)
                raise AgentUnavailableError("foundry_http", code, **fields)
            stage = "envelope"
            try:
                result = _Response.model_validate_json(response.content)
                if result.status != "completed":
                    raise ValueError
                stage = "assistant_message"
                messages = [item for item in result.output if item.type == "message"]
                if len(messages) != 1 or messages[0].role != "assistant":
                    raise ValueError
                stage = "output_text"
                parts = messages[0].content or []
                if len(parts) != 1 or parts[0].type != "output_text" or not parts[0].text:
                    raise ValueError
                if isinstance(prepared.context, PlanningInputV2):
                    stage = "plan_json"
                    parse_unique_json(parts[0].text)
                    stage = "plan_schema"
                    return FunctionalPlanV2.model_validate_json(parts[0].text)
                stage = "plan_schema"
                return FunctionalPlan.model_validate_json(parts[0].text)
            except ValueError, RecursionError:
                code, fields = _diagnose(response.content, response.status_code)
                if fields.get("status") in ("failed", "incomplete"):
                    raise AgentResponseError("agent", code, **fields) from None
                raise AgentResponseError("foundry_response", "invalid_" + stage, **fields) from None
