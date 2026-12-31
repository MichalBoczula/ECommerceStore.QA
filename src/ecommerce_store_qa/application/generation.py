from typing import Protocol
from uuid import UUID, uuid5

from pydantic import ValidationError

from ecommerce_store_qa.application.authoring_context import AuthoringContext
from ecommerce_store_qa.application.e2e_models import E2EModel
from ecommerce_store_qa.application.planning_models import FunctionalPlan, PlanRequest, PlanRequestV2
from ecommerce_store_qa.application.planning_service import (
    PlanMismatchError,
    PlanningService,
    PreparedInput,
    ValidationReceipt,
)
from ecommerce_store_qa.application.session_service import (
    CaptureExchange,
    ExchangeConflictError,
    ExchangeNotFoundError,
    canonical_json,
)
from ecommerce_store_qa.domain.session import ExchangeSource


class AgentUnavailableError(Exception):
    pass


class AgentResponseError(Exception):
    pass


class Planner(Protocol):
    @property
    def version(self) -> str: ...
    async def generate(self, plan_id: UUID, prepared: PreparedInput, context: AuthoringContext) -> FunctionalPlan: ...


class GeneratedPlan(E2EModel):
    plan: FunctionalPlan
    receipt: ValidationReceipt
    agent_version: str


class GenerationService:
    def __init__(self, planning: PlanningService, agent: Planner | None) -> None:
        self.planning = planning
        self.agent = agent

    async def read(self, session_id: UUID, plan_id: UUID) -> GeneratedPlan:
        saved = await self.planning.sessions.get_exchange(session_id, uuid5(plan_id, "qa-generated-plan-v1"))
        if saved.source != ExchangeSource.GENERATED_PLAN:
            raise ExchangeConflictError
        try:
            result = GeneratedPlan.model_validate_json(saved.response_json)
        except ValidationError:
            raise ExchangeConflictError from None
        if await self.planning.validate(session_id, plan_id, result.plan) != result.receipt:
            raise ExchangeConflictError
        return result

    async def generate(self, session_id: UUID, plan_id: UUID, body: PlanRequestV2 | PlanRequest) -> GeneratedPlan:
        prepared = await self.planning.prepare(session_id, plan_id, body)
        # Keep replay and pin conflicts consistent across both PUTs. Never send v2 to a v1 planner.
        if isinstance(body, PlanRequestV2):
            raise AgentUnavailableError
        try:
            return await self.read(session_id, plan_id)
        except ExchangeNotFoundError:
            pass
        if self.agent is None:
            raise AgentUnavailableError
        context = await self.planning.contexts.pin(session_id)
        plan = await self.agent.generate(plan_id, prepared, context)
        try:
            receipt = await self.planning.validate(session_id, plan_id, plan)
        except PlanMismatchError:
            raise AgentResponseError from None
        result = GeneratedPlan(plan=plan, receipt=receipt, agent_version=self.agent.version)
        capture = CaptureExchange(
            ExchangeSource.GENERATED_PLAN,
            canonical_json({"planId": str(plan_id), "inputSha256": prepared.input_sha256}),
            result.model_dump_json(by_alias=True),
            None,
        )
        try:
            await self.planning.sessions.capture(session_id, uuid5(plan_id, "qa-generated-plan-v1"), capture)
        except ExchangeConflictError:
            # Concurrent completions share the first persisted result.
            return await self.read(session_id, plan_id)
        return result
