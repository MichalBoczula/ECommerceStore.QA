"""Public diagnostics for known QA Agent rule/reason pairs only."""

_BINDING_MESSAGES = {
    ("case_variant", "no_match"): "No BDD example matches the scenario. Check the criterion, HTTP status and amount.",
    ("case_variant", "ambiguous_match"): "Several BDD examples match this scenario. Check for duplicate variants.",
    (
        "blocked_required",
        "no_match",
    ): "No BDD case supports a scenario. Mark the criterion blocked and explain the gap.",
    ("blocked_required", "ambiguous_match"): (
        "The evidence does not identify a unique case. Check the BA outcome and linked BDD examples."
    ),
    ("historical_variant", "missing_history"): (
        "No passing Allure result matches the recorded BDD example. Check the evidence snapshot."
    ),
    ("historical_variant", "ambiguous_match"): (
        "Several historical references match the BDD example. Check the Allure links for this criterion."
    ),
    ("historical_variant", "wrong_history"): (
        "The citations do not match the historical Allure result. Check the recorded BDD amount and status."
    ),
    ("historical_variant", "duplicate_source"): (
        "The scenario cites the same BA source more than once. Check the scenario source IDs."
    ),
    ("technical_variant", "wrong_technical_sources"): (
        "Technical citations do not match the contract and BDD case. Include Amount policies only for rejections."
    ),
}


def binding_message(rule: str, reason: str) -> str | None:
    return _BINDING_MESSAGES.get((rule, reason))
