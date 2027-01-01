from typing import Protocol
from uuid import UUID, uuid5

from ecommerce_store_qa.application.authoring_context import AuthoringContext
from ecommerce_store_qa.application.contracts_v2 import FunctionalPlanV2, parse_unique_json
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


class AgentError(Exception):
    def __init__(self, stage: str, cause: str, **fields: str):
        self.stage = stage
        self.cause = cause
        self.fields = fields
        super().__init__(cause)


class AgentUnavailableError(AgentError):
    pass


class AgentResponseError(AgentError):
    pass


class Planner(Protocol):
    @property
    def version(self) -> str: ...
    async def generate(
        self, plan_id: UUID, prepared: PreparedInput, context: AuthoringContext
    ) -> FunctionalPlanV2 | FunctionalPlan: ...


class GeneratedPlan(E2EModel):
    plan: FunctionalPlanV2 | FunctionalPlan
    receipt: ValidationReceipt
    agent_version: str


class GenerationService:
    def __init__(self, planning: PlanningService, agent: Planner | None, v2_version: str | None = None) -> None:
        self.planning = planning
        self.agent = agent
        self.v2_version = v2_version

    async def read(self, session_id: UUID, plan_id: UUID) -> GeneratedPlan:
        saved = await self.planning.sessions.get_exchange(session_id, uuid5(plan_id, "qa-generated-plan-v1"))
        if saved.source != ExchangeSource.GENERATED_PLAN:
            raise ExchangeConflictError
        try:
            parse_unique_json(saved.response_json)
            result = GeneratedPlan.model_validate_json(saved.response_json)
        except ValueError, RecursionError:
            raise ExchangeConflictError from None
        if await self.planning.validate(session_id, plan_id, result.plan) != result.receipt:
            raise ExchangeConflictError
        return result

    async def generate(self, session_id: UUID, plan_id: UUID, body: PlanRequestV2 | PlanRequest) -> GeneratedPlan:
        prepared = await self.planning.prepare(session_id, plan_id, body)
        try:
            return await self.read(session_id, plan_id)
        except ExchangeNotFoundError:
            pass
        if self.agent is None or (isinstance(body, PlanRequestV2) and self.v2_version != self.agent.version):
            raise AgentUnavailableError("configuration", "agent_disabled" if self.agent is None else "version_mismatch")
        context = await self.planning.contexts.pin(session_id)
        plan = await self.agent.generate(plan_id, prepared, context)
        try:
            receipt = await self.planning.validate(session_id, plan_id, plan)
        except PlanMismatchError as exc:
            fields: dict[str, str] = {}
            if exc.mismatch:
                fields.update(rule=exc.mismatch.rule, criterionIndex=str(exc.mismatch.index))
            raise AgentResponseError("api_validation", "plan_mismatch", **fields) from None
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
