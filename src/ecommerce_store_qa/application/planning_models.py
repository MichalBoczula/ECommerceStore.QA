from datetime import datetime
from typing import Annotated, Any, Literal, Self
from uuid import UUID

from pydantic import ConfigDict, Field, StringConstraints, field_validator, model_validator

from ecommerce_store_qa.application.e2e_models import E2EModel, JiraIssue

type Text = Annotated[str, StringConstraints(min_length=1, pattern=r"\S")]
type Digest = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
type Commit = Annotated[str, Field(pattern=r"^[a-f0-9]{40}$")]


class Cited(E2EModel):
    source_ids: list[Text] = Field(min_length=1)


class Actor(E2EModel):
    id: Text
    name: Text


class Step(Cited):
    id: Text
    actor_id: Text
    kind: Literal["start", "task", "decision", "end"]
    label: Text
    action_type: Text | None = None


class Transition(Cited):
    from_id: Text
    to_id: Text
    kind: Literal["main", "exception"]
    condition: str


class Description(Cited):
    text: Text


class Rule(Cited):
    step_id: Text
    field: Text
    rule: Text
    on_failure: Text | None
    evidence: Literal["documented", "verified_by_bdd"]


class Acceptance(Cited):
    title: Text
    given: Text
    when: Text
    then: Text


class Process(E2EModel):
    title: Text
    actors: list[Actor] = Field(min_length=1)
    steps: list[Step] = Field(min_length=1)
    transitions: list[Transition]
    description: list[Description] | None = None
    validation_rules: list[Rule] | None = None
    acceptance_criteria: list[Acceptance] = Field(min_length=1)
    open_questions: list[Text]


class Evidence(E2EModel):
    id: Text
    title: Text
    service: Text
    snapshot_id: Text
    path: Text
    commit_sha: Commit
    bundle_sha256: Digest


class PlanningDraft(E2EModel):
    schema_version: Literal[1]
    snapshot_id: Text
    evidence_exchange_id: UUID
    process: Process
    sources: list[Evidence] = Field(min_length=1)
    jira_context: JiraIssue | None = None
    missing_evidence: list[str]
    limitations: list[str]


class Operation(E2EModel):
    service: Text
    method: Literal["GET", "POST", "PUT", "PATCH", "DELETE"]
    path: Text


class PublishedProcess(E2EModel):
    id: UUID
    session_id: UUID
    status: Literal["published"]
    approved_at: datetime
    published_at: datetime
    draft_sha256: Digest
    request: Operation
    draft: PlanningDraft
    jira_issue: JiraIssue


class StrictModel(E2EModel):
    model_config = ConfigDict(extra="forbid")


class PlanRequest(StrictModel):
    ba_session_id: UUID
    ba_run_id: UUID
    draft_sha256: Digest


class PlanRequestV2(PlanRequest):
    model_config = ConfigDict(validate_by_name=False, validate_by_alias=True)
    planning_version: Literal[2]

    @field_validator("planning_version", mode="before")
    @classmethod
    def exact_version(cls, value: object) -> object:
        # Literal[2] alone also accepts the floating-point value 2.0.
        if type(value) is not int:
            raise ValueError("Expected integer planningVersion")
        return value

    def pins(self) -> PlanRequest:
        return PlanRequest(ba_session_id=self.ba_session_id, ba_run_id=self.ba_run_id, draft_sha256=self.draft_sha256)


class PlanningInput(StrictModel):
    ba: PlanRequest
    jira_issue_key: Text
    service: Text
    method: Literal["GET", "POST", "PUT", "PATCH", "DELETE"]
    path: Text = Field(pattern=r"^/[^/]")
    draft: PlanningDraft
    e2e_commit_sha: Annotated[Commit, Field(alias="e2eCommitSha")]
    template_version: Text
    template_sha256: Digest

    @model_validator(mode="after")
    def check_references(self) -> Self:
        draft = self.draft
        process = draft.process
        sources = {s.id for s in draft.sources}
        if len(sources) != len(draft.sources) or any(
            s.snapshot_id != draft.snapshot_id or s.service != self.service for s in draft.sources
        ):
            raise ValueError("Inconsistent source set")
        pointer = self.path.replace("~", "~0").replace("/", "~1")
        expected = f"sources/openapi.json#/paths/{pointer}/{self.method.lower()}"
        if not any(s.path == expected for s in draft.sources):
            raise ValueError("Missing operation contract")
        if draft.jira_context:
            sources.add(f"jira:{draft.jira_context.key}")
        claims: list[Cited] = [
            *process.steps,
            *process.transitions,
            *process.acceptance_criteria,
            *(process.description or []),
            *(process.validation_rules or []),
        ]
        if any(not set(item.source_ids) <= sources for item in claims):
            raise ValueError("Unknown BA citation")
        actors = {a.id for a in process.actors}
        steps = {step.id for step in process.steps}
        if (
            len(actors) != len(process.actors)
            or len(steps) != len(process.steps)
            or any(step.actor_id not in actors for step in process.steps)
            or any(t.from_id not in steps or t.to_id not in steps for t in process.transitions)
            or any(rule.step_id not in steps for rule in process.validation_rules or [])
        ):
            raise ValueError("Invalid process references")
        return self


class Scenario(StrictModel):
    scenario_id: Text = Field(pattern=r"^[A-Za-z0-9_.-]+$")
    title: Text
    source_ids: list[Text] = Field(min_length=1)
    given: Text
    when: Text
    then: Text
    fixtures: list[Text]
    expected_status: int = Field(strict=True, ge=100, le=599)
    assertions: list[Text] = Field(min_length=1)


class CriterionFields[S: Scenario](StrictModel):
    criterion_index: int = Field(strict=True, ge=0)
    status: Literal["proposed", "partial", "blocked"]
    scenarios: list[S]
    gaps: list[Text]

    @model_validator(mode="after")
    def check_status(self) -> Self:
        if bool(self.scenarios) != (self.status != "blocked") or bool(self.gaps) != (self.status != "proposed"):
            raise ValueError("Partial coverage needs scenarios and gaps. Blocked criteria need only gaps.")
        return self


class CriterionPlan(CriterionFields[Scenario]):
    pass


class PlanFields[C: CriterionFields[Any]](StrictModel):
    input_sha256: Digest
    criteria: list[C] = Field(min_length=1)

    def validate_against(self, context: PlanningInput) -> None:
        criteria = context.draft.process.acceptance_criteria
        if sorted(c.criterion_index for c in self.criteria) != list(range(len(criteria))):
            raise ValueError("Each BA criterion must appear exactly once")
        seen: set[str] = set()
        for item in self.criteria:
            allowed = set(criteria[item.criterion_index].source_ids)
            for scenario in item.scenarios:
                if scenario.scenario_id in seen or not set(scenario.source_ids) <= allowed:
                    raise ValueError("Duplicate scenario or unrelated evidence")
                seen.add(scenario.scenario_id)


class FunctionalPlan(PlanFields[CriterionPlan]):
    pass
