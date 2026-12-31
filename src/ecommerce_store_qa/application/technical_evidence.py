"""Read the approved BA pair and project only the products.browse.v1 facts."""

from typing import Protocol
from uuid import UUID

from ecommerce_store_qa.application.authoring_context import AuthorSessionRequiredError
from ecommerce_store_qa.application.browse_cases import browse_cases
from ecommerce_store_qa.application.browse_contract import browse_contract
from ecommerce_store_qa.application.e2e_models import BaHandoffError
from ecommerce_store_qa.application.evidence_models import EvidenceExchange, Rule, TechnicalEvidence
from ecommerce_store_qa.application.planning_models import Evidence, PlanRequest, PublishedProcess
from ecommerce_store_qa.application.session_service import ExchangeTooLargeError, canonical_json
from ecommerce_store_qa.domain.session import Operation, Session

MAX_PROJECTION_BYTES = 64 * 1024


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


class EvidenceReader(PlanningReader, Protocol):
    async def read_exchange(self, session_id: UUID, exchange_id: UUID) -> EvidenceExchange: ...


async def read_technical_evidence(
    reader: EvidenceReader, session: Session, body: PlanRequest
) -> tuple[PublishedProcess, TechnicalEvidence]:
    if session.operation != Operation.AUTHOR:
        raise AuthorSessionRequiredError
    handoff = await read_published(reader, session, body)
    exchange = await reader.read_exchange(handoff.session_id, handoff.draft.evidence_exchange_id)
    return handoff, project_evidence(handoff, exchange)


def _index(items: list[Evidence]) -> dict[str, Evidence]:
    index = {source.id: source for source in items}
    if len(index) != len(items):
        raise BaHandoffError
    return index


def _verify(handoff: PublishedProcess, exchange: EvidenceExchange) -> tuple[dict[str, Evidence], str]:
    bundle = exchange.response
    op = handoff.request
    contract = bundle.contract
    if (op.service, op.method, op.path) != ("products", "GET", "/mobile-phones") or (
        exchange.id != handoff.draft.evidence_exchange_id
        or exchange.session_id != handoff.session_id
        or (exchange.request.service, exchange.request.method, exchange.request.path)
        != (op.service, op.method, op.path)
        or bundle.schema_version != 1
        or bundle.service != op.service
        or bundle.snapshot_id != handoff.draft.snapshot_id
        or (contract.method, contract.path) != (op.method, op.path)
    ):
        raise BaHandoffError
    approved = _index(handoff.draft.sources)
    captured = _index(bundle.sources)
    (ref,) = contract.source_ids
    root = approved[ref]
    if root.path != "sources/openapi.json#/paths/~1mobile-phones/get":
        raise BaHandoffError
    for key, source in approved.items():
        other = captured[key]
        if (
            source.service != op.service
            or source.snapshot_id != bundle.snapshot_id
            or source.path != other.path
            or other.service != source.service
            or other.snapshot_id != source.snapshot_id
            or (source.commit_sha, source.bundle_sha256) != (other.commit_sha, other.bundle_sha256)
            or (source.commit_sha, source.bundle_sha256) != (root.commit_sha, root.bundle_sha256)
        ):
            raise BaHandoffError
    for item in [*bundle.scenarios, *bundle.validation_rules]:
        if not set(item.source_ids) <= captured.keys():
            raise BaHandoffError
    allowed = set(approved)
    if handoff.draft.jira_context:
        allowed.add(f"jira:{handoff.draft.jira_context.key}")
    process = handoff.draft.process
    claims = [
        *process.acceptance_criteria,
        *process.steps,
        *process.transitions,
        *(process.validation_rules or []),
        *(process.description or []),
    ]
    if any(not set(c.source_ids) <= allowed for c in claims):
        raise BaHandoffError
    return approved, ref


def project_evidence(handoff: PublishedProcess, exchange: EvidenceExchange) -> TechnicalEvidence:
    bundle = exchange.response
    try:
        sources, ref = _verify(handoff, exchange)
        parameters, replies = browse_contract(bundle.contract)
        cases, gaps = browse_cases(handoff.draft.process, bundle.scenarios, sources)
        rules = [
            Rule(field=r.field, description=r.description, source_ids=sorted(r.source_ids))
            for r in bundle.validation_rules
            if r.field.casefold() == "amount"
            and all(
                k in sources and sources[k].path.startswith("sources/validation-policies.json#") for k in r.source_ids
            )
        ]
        result = TechnicalEvidence(
            schema_version=1,
            profile="products.browse.v1",
            exchange_id=exchange.id,
            snapshot_id=bundle.snapshot_id,
            contract_source_id=ref,
            parameters=parameters,
            responses=replies,
            rules=sorted(rules, key=lambda r: (r.field, r.source_ids, r.description)),
            cases=cases,
            gaps=gaps,
        )
    except ValueError, KeyError:
        raise BaHandoffError from None
    if len(canonical_json(result.model_dump(mode="json", by_alias=True)).encode()) > MAX_PROJECTION_BYTES:
        raise ExchangeTooLargeError
    return result
