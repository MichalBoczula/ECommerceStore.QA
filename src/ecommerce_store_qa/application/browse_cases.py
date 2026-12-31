"""Link a cited historical result to an unambiguous producer example."""

import json
import re
from dataclasses import dataclass

from pydantic import BaseModel

from ecommerce_store_qa.application.evidence_models import CapturedCase, Case, Fact, Gap
from ecommerce_store_qa.application.planning_models import Evidence, Process

_ACTION = re.compile(r"i request mobile phones with amount (-?\d+)")
_FAILURE = "i send this request during the read failure"
_OUTCOMES = {
    "the catalogue page contains exactly these phones in order": 200,
    "an empty mobile phone list is returned": 200,
    "the mobile phone request fails with validation error": 400,
    "the read failure returns this safe problem": 500,
}
_KEYS = {
    "StatusCode",
    "ContentType",
    "Code",
    "ErrorCount",
    "MissingPropertiesCount",
    "ErrorName",
    "ErrorMessage",
    "ErrorEntity",
    "Title",
    "Detail",
    "Method",
    "Path",
}


class _Name(BaseModel):
    name: str


class _Param(_Name):
    value: str


class _Result(BaseModel):
    steps: list[_Name]
    parameters: list[_Param]
    status: str


class _Cell(BaseModel):
    value: str


class _Row(BaseModel):
    cells: list[_Cell]


class _Table(BaseModel):
    rows: list[_Row]


class _Block(BaseModel):
    dataTable: _Table


@dataclass(frozen=True)
class _Match:
    action: str
    outcome: str
    amount: int | None


def _steps(lines: list[str], values: dict[str, str], *, bdd: bool) -> _Match:
    steps = [re.sub(r"^(given|when|then|and) ", "", " ".join(line.lower().split())) for line in lines]
    (outcome,) = [s for s in steps if s in _OUTCOMES]
    (action,) = [s for s in steps if s == _FAILURE or _ACTION.fullmatch(s)]
    amount = None
    if action == _FAILURE:
        if _OUTCOMES[outcome] != 500 or "mobile phone reads fail unexpectedly" not in steps:
            raise ValueError
        if bdd:
            path = re.fullmatch(r"/mobile-phones\?amount=([0-9]+)", values["Path"])
            if values["Method"] != "GET" or not path or int(path[1]) <= 0:
                raise ValueError
            amount = int(path[1])
    else:
        amount = int(action.split()[-1])
        if _OUTCOMES[outcome] != (400 if amount <= 0 else 200):
            raise ValueError
        if "empty mobile phone list" in outcome and "no mobile phones exist in the database" not in steps:
            raise ValueError
    if amount is not None and not -(2**31) <= amount < 2**31:
        raise ValueError
    return _Match(action, outcome, amount)


def _historical(record: CapturedCase) -> _Match:
    result = _Result.model_validate_json(record.content)
    if record.execution_status != result.status or result.status != "passed":
        raise ValueError
    key = _steps([step.name for step in result.steps], {}, bdd=False)
    for param in result.parameters:
        if param.name == "amount":
            value: object = json.loads(param.value)
            if str(value) != str(key.amount):
                raise ValueError
    return key


def _example(record: CapturedCase) -> tuple[_Match, dict[str, str]]:
    values: dict[str, str] = {}
    lines: list[str] = []
    for line in record.content.splitlines():
        if line.lstrip().startswith("@"):
            continue
        if not line.lstrip().startswith("{"):
            lines.append(line)
            continue
        header, *rows = _Block.model_validate_json(line).dataTable.rows
        columns = [cell.value for cell in header.cells]
        for row in rows:
            cells = [cell.value for cell in row.cells]
            if columns == ["Field", "Value"]:
                name, value = cells
                if name in _KEYS:
                    if name in values or not value.strip():
                        raise ValueError
                    values[name] = value
            elif "StatusCode" in columns:
                status = cells[columns.index("StatusCode")]
                if values.setdefault("StatusCode", status) != status:
                    raise ValueError
    key = _steps(lines, values, bdd=True)
    status = _OUTCOMES[key.outcome]
    if values["StatusCode"] != str(status):
        raise ValueError
    if status == 200:
        return key, {}
    if values["ContentType"] != "application/problem+json":
        raise ValueError
    needed = {"Code", "ErrorCount", "MissingPropertiesCount"}
    needed.update({"ErrorEntity", "ErrorMessage", "ErrorName"} if status == 400 else {"Title", "Detail"})
    if not needed <= values.keys():
        raise ValueError
    values.pop("Method", None)
    values.pop("Path", None)
    return key, values


def browse_cases(
    process: Process, records: list[CapturedCase], sources: dict[str, Evidence]
) -> tuple[list[Case], list[Gap]]:
    results: dict[str, list[_Match]] = {}
    examples: list[tuple[str, _Match, dict[str, str]]] = []
    for record in records:
        if len(record.source_ids) != 1:
            continue
        ref = record.source_ids[0]
        if ref not in sources:
            continue
        path = sources[ref].path
        try:
            if path.startswith("allure-results/") and path.endswith("-result.json"):
                results.setdefault(ref, []).append(_historical(record))
            elif path.startswith("bdd/") and ".feature#case-" in path:
                key, values = _example(record)
                examples.append((ref, key, values))
        except ValueError, KeyError, IndexError, RecursionError:
            # An optional case cannot authorize assertions when parsing fails.
            continue

    cases: list[Case] = []
    gaps: list[Gap] = []
    for index, criterion in enumerate(process.acceptance_criteria):
        refs = sorted(
            {r for r in criterion.source_ids if r in sources and sources[r].path.startswith("allure-results/")}
        )
        if not refs:
            gaps.append(Gap(criterion_index=index, code="unlinked_case", detail="No cited execution to link."))
        for ref in refs:
            matches = results.get(ref, [])
            pairs = [
                (r, k, v)
                for r, k, v in examples
                if len(matches) == 1
                and (k.action, k.outcome) == (matches[0].action, matches[0].outcome)
                and (matches[0].amount is None or k.amount == matches[0].amount)
            ]
            if len(pairs) != 1:
                conflict = any(v != pairs[0][2] for _, _, v in pairs)
                gaps.append(
                    Gap(
                        criterion_index=index,
                        code="conflicting_case" if conflict else "unlinked_case",
                        detail=f"No unique consistent BDD case for {ref}.",
                    )
                )
                continue
            bdd, match, values = pairs[0]
            assert match.amount is not None
            status = _OUTCOMES[match.outcome]
            cases.append(
                Case(
                    criterion_index=index,
                    kind="allure",
                    amount=match.amount,
                    status=status,
                    execution_status="passed",
                    source_ids=[ref],
                    facts=[],
                )
            )
            cases.append(
                Case(
                    criterion_index=index,
                    kind="bdd",
                    amount=match.amount,
                    status=status,
                    execution_status=None,
                    source_ids=[bdd],
                    facts=[Fact(key=k, value=v) for k, v in sorted(values.items())],
                )
            )
    cases.sort(key=lambda c: (c.criterion_index, c.amount, c.kind, c.source_ids))
    return cases, gaps
