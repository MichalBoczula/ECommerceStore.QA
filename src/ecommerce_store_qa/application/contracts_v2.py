"""Closed v2 output contract. Recompute assertions independently of the hosted agent."""

from json import dumps, loads
from typing import Annotated, Literal

from pydantic import ConfigDict, Field, field_validator

from .evidence_models import PlanningInputV2
from .planning_models import CriterionFields, PlanFields, PlanningInput, Scenario, StrictModel, Text


def _unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate JSON key")
    return result


def _invalid_constant(_: str) -> None:
    raise ValueError("Non-finite JSON value")


def parse_unique_json(text: str) -> object:
    return loads(text, object_pairs_hook=_unique, parse_constant=_invalid_constant)


def _canonical(value: object) -> str:
    return dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)


type Amount = Annotated[int, Field(ge=-(2**31), le=2**31 - 1)]


class Check(StrictModel):
    model_config = ConfigDict(strict=True, validate_by_name=False, validate_by_alias=True)
    field: Text
    check: Literal["equals", "uuid", "non-empty", "length", "max-length", "sequence"]
    expected_json: Text

    @field_validator("expected_json")
    @classmethod
    def normalize(cls, value: str) -> str:
        if len(value.encode()) > 4096:
            raise ValueError("Expected JSON too large")
        canonical = _canonical(parse_unique_json(value))
        if len(canonical.encode()) > 4096:
            raise ValueError("Canonical expected JSON too large")
        return canonical


class ScenarioV2(Scenario):
    model_config = ConfigDict(strict=True, validate_by_name=False, validate_by_alias=True)
    amount: Amount
    technical_source_ids: list[Text] = Field(min_length=1)
    readiness: Literal["ready", "requires_fixture"]
    checks: list[Check] = Field(min_length=1, max_length=32)


class CriterionPlanV2(CriterionFields[ScenarioV2]):
    model_config = ConfigDict(strict=True, validate_by_name=False, validate_by_alias=True)


class FunctionalPlanV2(PlanFields[CriterionPlanV2]):
    model_config = ConfigDict(strict=True, validate_by_name=False, validate_by_alias=True)
    planning_version: Literal[2]

    @field_validator("planning_version", mode="before")
    @classmethod
    def exact_version(cls, value: object) -> object:
        if type(value) is not int:
            raise ValueError("Expected integer planningVersion")
        return value

    def validate_against(self, context: PlanningInput) -> None:
        from .semantics import Mismatch, validate_semantics

        super().validate_against(context)
        if not isinstance(context, PlanningInputV2):
            raise ValueError("Missing technical evidence")
        for item in self.criteria:
            for scenario in item.scenarios:
                if scenario.assertions != [f"{c.field} {c.check} {c.expected_json}" for c in scenario.checks]:
                    raise Mismatch("display_assertions", item.criterion_index)
        validate_semantics(self, context)
