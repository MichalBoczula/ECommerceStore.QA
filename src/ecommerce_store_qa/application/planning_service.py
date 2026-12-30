from hashlib import sha256
from typing import Protocol
from uuid import UUID

from pydantic import ValidationError

from ecommerce_store_qa.application.authoring_context import AuthorSessionRequiredError, ContextService
from ecommerce_store_qa.application.e2e_models import BaHandoffError, E2EModel, E2EUnavailableError
from ecommerce_store_qa.application.planning_models import FunctionalPlan, PlanningInput, PlanRequest, PublishedProcess
from ecommerce_store_qa.application.session_service import (
    CaptureExchange,
    ExchangeConflictError,
    ExchangeNotFoundError,
    SessionService,
    canonical_json,
)
from ecommerce_store_qa.domain.session import Exchange, ExchangeSource, Operation, Session


class PlanningReader(Protocol):
    async def read_process(self, session_id: UUID, run_id: UUID) -> PublishedProcess: ...


async def read_published(reader: PlanningReader, session: Session, body: PlanRequest) -> PublishedProcess:
    handoff = await reader.read_process(body.ba_session_id, body.ba_run_id)
    if (
        handoff.id != body.ba_run_id
        or handoff.session_id != body.ba_session_id
        or handoff.draft_sha256 != body.draft_sha256
        or session.snapshot_id not in (None, handoff.draft.snapshot_id)
        or session.jira_issue_key not in (None, handoff.jira_issue.key)
    ):
        raise BaHandoffError
    return handoff


class PlanMismatchError(Exception):
    pass


class PreparedInput(E2EModel):
    input_sha256: str
    context: PlanningInput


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
        context = PlanningInput.model_validate_json(exchange.response_json)
    except ValidationError:
        raise ExchangeConflictError from None
    if exchange.request_json != _json(context.ba):
        raise ExchangeConflictError
    return PreparedInput(input_sha256=sha256(exchange.response_json.encode()).hexdigest(), context=context)


class PlanningService:
    def __init__(self, sessions: SessionService, contexts: ContextService, reader: PlanningReader | None) -> None:
        self.sessions = sessions
        self.contexts = contexts
        self.reader = reader

    async def prepare(self, session_id: UUID, plan_id: UUID, body: PlanRequest) -> PreparedInput:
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
        handoff = await read_published(self.reader, session, body)
        e2e = await self.contexts.pin(session_id)
        try:
            context = PlanningInput(
                ba=body,
                jira_issue_key=handoff.jira_issue.key,
                service=handoff.request.service,
                method=handoff.request.method,
                path=handoff.request.path,
                draft=handoff.draft,
                e2e_commit_sha=e2e.commit_sha,
                template_version=e2e.template_version,
                template_sha256=e2e.template_sha256,
            )
        except ValidationError:
            raise BaHandoffError from None
        capture = CaptureExchange(ExchangeSource.PLANNING, _json(body), _json(context), None)
        return _prepared(await self.sessions.capture(session_id, plan_id, capture))

    async def validate(self, session_id: UUID, plan_id: UUID, plan: FunctionalPlan) -> ValidationReceipt:
        prepared = _prepared(await self.sessions.get_exchange(session_id, plan_id))
        if prepared.input_sha256 != plan.input_sha256:
            raise PlanMismatchError
        try:
            plan.validate_against(prepared.context)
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
