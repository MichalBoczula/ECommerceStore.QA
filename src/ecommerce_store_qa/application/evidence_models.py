"""Wire boundaries for the captured BA subset and the closed QA projection."""

from typing import Literal
from uuid import UUID

from pydantic import Field, JsonValue, StrictInt, model_validator

from ecommerce_store_qa.application.e2e_models import E2EModel
from ecommerce_store_qa.application.planning_models import Evidence, Operation, PlanningInput, StrictModel, Text


class Lookup(Operation):
    kind: Literal["operation-evidence"]


class Contract(E2EModel):
    method: Text
    path: Text
    source_ids: list[Text]
    parameters: list[dict[str, JsonValue]]
    responses: dict[str, JsonValue]
    reference_schemas: dict[str, JsonValue]


class CapturedCase(E2EModel):
    source_ids: list[Text] = Field(min_length=1)
    content: str
    execution_status: str | None


class Rule(E2EModel):
    field: Text
    description: Text
    source_ids: list[Text] = Field(min_length=1)


class Bundle(E2EModel):
    schema_version: StrictInt
    service: Text
    snapshot_id: Text
    contract: Contract
    sources: list[Evidence]
    scenarios: list[CapturedCase]
    validation_rules: list[Rule]


class EvidenceExchange(E2EModel):
    id: UUID
    session_id: UUID
    source: Literal["rag"]
    request: Lookup
    response: Bundle


class Parameter(StrictModel):
    name: Text
    location: Text = Field(serialization_alias="in", validation_alias="in")
    required: bool
    type: Text
    format: str | None


class SchemaField(StrictModel):
    pointer: str
    type: Text
    format: str | None
    required: bool


class Reply(StrictModel):
    status: int
    media_type: Text
    fields: list[SchemaField]


class Fact(StrictModel):
    key: Text
    value: Text


class Case(StrictModel):
    criterion_index: int
    kind: Literal["bdd", "allure"]
    amount: int
    status: int
    execution_status: str | None
    source_ids: list[Text]
    facts: list[Fact]


class Gap(StrictModel):
    criterion_index: int
    code: Literal["unlinked_case", "conflicting_case"]
    detail: Text


class TechnicalEvidence(StrictModel):
    schema_version: Literal[1]
    profile: Literal["products.browse.v1"]
    exchange_id: UUID
    snapshot_id: Text
    contract_source_id: Text
    parameters: list[Parameter]
    responses: list[Reply]
    rules: list[Rule]
    cases: list[Case]
    gaps: list[Gap]


class PlanningInputV2(PlanningInput):
    planning_version: Literal[2]
    technical_evidence: TechnicalEvidence

    @model_validator(mode="after")
    def verify_evidence(self) -> PlanningInputV2:
        evidence = self.technical_evidence
        if (
            (self.service, self.method, self.path) != ("products", "GET", "/mobile-phones")
            or evidence.exchange_id != self.draft.evidence_exchange_id
            or evidence.snapshot_id != self.draft.snapshot_id
        ):
            raise ValueError("Mismatched evidence pins")
        sources = {s.id: s.path for s in self.draft.sources}
        if sources.get(evidence.contract_source_id) != "sources/openapi.json#/paths/~1mobile-phones/get":
            raise ValueError("Mismatched operation source")
        criteria = self.draft.process.acceptance_criteria
        for item in [*evidence.cases, *evidence.gaps]:
            if not 0 <= item.criterion_index < len(criteria):
                raise ValueError("Unknown evidence criterion")
        for claim in [*evidence.cases, *evidence.rules]:
            if not claim.source_ids or not set(claim.source_ids) <= sources.keys():
                raise ValueError("Unknown technical source")
        for case in evidence.cases:
            if case.kind == "allure" and not set(case.source_ids) <= set(criteria[case.criterion_index].source_ids):
                raise ValueError("Unrelated historical result")
        return self
