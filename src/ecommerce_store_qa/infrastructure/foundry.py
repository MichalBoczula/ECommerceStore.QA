from asyncio import timeout, to_thread
from collections.abc import Callable
from logging import getLogger
from uuid import UUID

from azure.core.exceptions import AzureError
from httpx2 import AsyncClient, RequestError
from opentelemetry.trace import get_tracer
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator
from pydantic import BaseModel

from ecommerce_store_qa.application.authoring_context import AuthoringContext
from ecommerce_store_qa.application.contracts_v2 import FunctionalPlanV2, parse_unique_json
from ecommerce_store_qa.application.evidence_models import PlanningInputV2
from ecommerce_store_qa.application.generation import AgentResponseError, AgentUnavailableError
from ecommerce_store_qa.application.planning_models import FunctionalPlan
from ecommerce_store_qa.application.planning_service import PreparedInput
from ecommerce_store_qa.application.session_service import canonical_json

logger = getLogger(__name__)


class _Part(BaseModel):
    type: str
    text: str | None = None


class _Item(BaseModel):
    type: str
    role: str | None = None
    content: list[_Part] | None = None


class _Failure(BaseModel):
    metadata: dict[str, object]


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
            except AzureError, RequestError, TimeoutError:
                logger.warning("QA Foundry request unavailable for plan %s", plan_id)
                raise AgentUnavailableError from None
            span.set_attribute("http.response.status_code", response.status_code)
            if not response.is_success:
                try:
                    code = _Failure.model_validate_json(response.content).metadata.get("qa_error_code")
                except ValueError:
                    code = None
                if code in ("plan_mismatch", "invalid_schema"):
                    raise AgentResponseError
                logger.warning("QA Foundry HTTP %d for plan %s", response.status_code, plan_id)
                raise AgentUnavailableError
            try:
                result = _Response.model_validate_json(response.content)
                messages = [item for item in result.output if item.type == "message"]
                if result.status != "completed" or len(messages) != 1 or messages[0].role != "assistant":
                    raise ValueError
                parts = messages[0].content or []
                if len(parts) != 1 or parts[0].type != "output_text" or not parts[0].text:
                    raise ValueError
                if isinstance(prepared.context, PlanningInputV2):
                    parse_unique_json(parts[0].text)
                    return FunctionalPlanV2.model_validate_json(parts[0].text)
                return FunctionalPlan.model_validate_json(parts[0].text)
            except ValueError, RecursionError:
                logger.warning("Invalid QA Foundry response for plan %s", plan_id)
                raise AgentResponseError from None
