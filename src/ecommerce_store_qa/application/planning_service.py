from hashlib import sha256
from uuid import UUID

from pydantic import TypeAdapter, ValidationError

from ecommerce_store_qa.application.authoring_context import AuthorSessionRequiredError, ContextService
from ecommerce_store_qa.application.contracts_v2 import FunctionalPlanV2
from ecommerce_store_qa.application.e2e_models import BaHandoffError, E2EModel, E2EUnavailableError
from ecommerce_store_qa.application.evidence_models import PlanningInputV2
from ecommerce_store_qa.application.planning_models import FunctionalPlan, PlanningInput, PlanRequest, PlanRequestV2
from ecommerce_store_qa.application.semantics import Mismatch
from ecommerce_store_qa.application.session_service import (
    CaptureExchange,
    ExchangeConflictError,
    ExchangeNotFoundError,
    SessionService,
    canonical_json,
)
from ecommerce_store_qa.application.technical_evidence import EvidenceReader, read_published, read_technical_evidence
from ecommerce_store_qa.domain.session import Exchange, ExchangeSource, Operation

_CONTEXT = TypeAdapter(PlanningInputV2 | PlanningInput)


class PlanMismatchError(Exception):
    def __init__(self, mismatch: Mismatch | None = None):
        self.mismatch = mismatch
        super().__init__("plan_mismatch")


class PreparedInput(E2EModel):
    input_sha256: str
    context: PlanningInputV2 | PlanningInput


class ValidationReceipt(E2EModel):
    input_sha256: str
    plan_sha256: str
    proposed: int
    partial: int
    blocked: int


def _json(model: E2EModel) -> str:
    return canonical_json(model.model_dump(mode="json", by_alias=True))


def _prepared(exchange: Exchange) -> PreparedInput:
    if exchange.source != ExchangeSource.PLANNING:
        raise ExchangeConflictError
    try:
        context = _CONTEXT.validate_json(exchange.response_json)
    except ValidationError:
        raise ExchangeConflictError from None
    pins = context.ba.model_dump(mode="json", by_alias=True)
    if isinstance(context, PlanningInputV2):
        pins["planningVersion"] = context.planning_version
        if _json(context) != exchange.response_json:
            raise ExchangeConflictError
    if exchange.request_json != canonical_json(pins):
        raise ExchangeConflictError
    return PreparedInput(input_sha256=sha256(exchange.response_json.encode()).hexdigest(), context=context)


class PlanningService:
    def __init__(self, sessions: SessionService, contexts: ContextService, reader: EvidenceReader | None) -> None:
        self.sessions = sessions
        self.contexts = contexts
        self.reader = reader

    async def prepare(self, session_id: UUID, plan_id: UUID, body: PlanRequestV2 | PlanRequest) -> PreparedInput:
        session = await self.sessions.get(session_id)
        if session.operation != Operation.AUTHOR:
            raise AuthorSessionRequiredError
        try:
            existing = await self.sessions.get_exchange(session_id, plan_id)
        except ExchangeNotFoundError:
            pass
        else:
            if existing.request_json != _json(body):
                raise ExchangeConflictError
            return _prepared(existing)
        if self.reader is None:
            raise E2EUnavailableError
        evidence = None
        if isinstance(body, PlanRequestV2):
            pins = body.pins()
            handoff, evidence = await read_technical_evidence(self.reader, session, pins)
        else:
            pins = body
            handoff = await read_published(self.reader, session, pins)
        e2e = await self.contexts.pin(session_id)
        try:
            context = PlanningInput(
                ba=pins,
                jira_issue_key=handoff.jira_issue.key,
                service=handoff.request.service,
                method=handoff.request.method,
                path=handoff.request.path,
                draft=handoff.draft,
                e2e_commit_sha=e2e.commit_sha,
                template_version=e2e.template_version,
                template_sha256=e2e.template_sha256,
            )
            if evidence is not None:
                context = PlanningInputV2.model_validate(
                    {
                        **context.model_dump(mode="json", by_alias=True),
                        "planningVersion": 2,
                        "technicalEvidence": evidence,
                    }
                )
        except ValidationError:
            raise BaHandoffError from None
        capture = CaptureExchange(ExchangeSource.PLANNING, _json(body), _json(context), None)
        return _prepared(await self.sessions.capture(session_id, plan_id, capture))

    async def validate(
        self, session_id: UUID, plan_id: UUID, plan: FunctionalPlanV2 | FunctionalPlan
    ) -> ValidationReceipt:
        prepared = _prepared(await self.sessions.get_exchange(session_id, plan_id))
        if (
            isinstance(prepared.context, PlanningInputV2) != isinstance(plan, FunctionalPlanV2)
            or prepared.input_sha256 != plan.input_sha256
        ):
            raise PlanMismatchError
        try:
            plan.validate_against(prepared.context)
        except Mismatch as error:
            raise PlanMismatchError(error) from None
        except ValueError:
            raise PlanMismatchError from None
        statuses = [c.status for c in plan.criteria]
        return ValidationReceipt(
            input_sha256=plan.input_sha256,
            plan_sha256=sha256(_json(plan).encode()).hexdigest(),
            proposed=statuses.count("proposed"),
            partial=statuses.count("partial"),
            blocked=statuses.count("blocked"),
        )
