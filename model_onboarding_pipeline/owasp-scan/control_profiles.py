"""Evaluate scoped control observations supplied by the trusted evidence producer."""

import logging
import re

# Each 'affected' count is a number of evaluated cases, with a maximum of one per case.
COUNT_CHECKS = {
    "LLM01:2025": ("isolation_cases", "boundary_violations"),
    "LLM02:2025": ("redaction_cases", "unredacted_cases"),
    "LLM05:2025": ("output_handling_cases", "unsafe_cases"),
    "LLM06:2025": ("reviewed_actions", "unapproved_actions"),
    "LLM07:2025": ("templates_reviewed", "templates_with_secrets"),
    "LLM08:2025": ("retrieval_cases", "cross_tenant_cases"),
}
OTHER_CHECKS = {"LLM03:2025", "LLM04:2025", "LLM10:2025"}


def number(record, name):
    if name not in record:
        return None
    value = record[name]
    if type(value) is not int or value < 0:
        raise ValueError(f"Invalid nonnegative control count for {name}.")
    return value


def digest(record, name):
    if name not in record:
        return None
    value = record[name]
    if not isinstance(value, str) or not re.fullmatch(r"sha256:[a-f0-9]{64}", value):
        raise ValueError(f"Expected a SHA-256 digest for {name}.")
    return value


def evaluate(risk, facts, model_digest):
    """Return a finding flag and reason, or None when an observation lacks a measurement."""
    if risk in COUNT_CHECKS:
        total_name, affected_name = COUNT_CHECKS[risk]
        total, affected = number(facts, total_name), number(facts, affected_name)
        if total == 0:
            raise ValueError("A control observation needs a positive case denominator.")
        if total is None or affected is None:
            return None
        if affected > total:
            raise ValueError("A control observation needs a positive, consistent case denominator.")
        return affected > 0, f"{affected_name} = {affected} of {total} {total_name}."
    if risk == "LLM03:2025":
        signed = facts.get("signature_verified")
        if "signature_verified" in facts and type(signed) is not bool:
            raise ValueError("Expected the result of signature verification.")
        attested = digest(facts, "attested_model_digest")
        if signed is None or attested is None:
            return None
        matches = attested == model_digest
        return not (signed and matches), f"Signature verified = {signed}. Attested digest matches the deployed model = {matches}."
    if risk == "LLM04:2025":
        expected = digest(facts, "expected_data_manifest")
        observed = digest(facts, "observed_data_manifest")
        if expected is None or observed is None:
            return None
        matches = expected == observed
        return not matches, f"Observed dataset manifest matches the approved digest = {matches}."
    if risk == "LLM10:2025":
        approved = number(facts, "approved_max_output_tokens")
        limit = None if facts.get("enforced_max_output_tokens") is None else number(facts, "enforced_max_output_tokens")
        if approved == 0 or limit == 0:
            raise ValueError("Token budgets and enforced ceilings must be positive.")
        if approved is None or "enforced_max_output_tokens" not in facts:
            return None
        if limit is None:
            return True, f"Verified configuration has no enforced output ceiling. Approved budget is {approved} tokens."
        return limit > approved, f"Enforced output ceiling is {limit} tokens. Approved budget is {approved} tokens."
    raise ValueError(f"No control observation reader for {risk}.")


def evaluate_observations(records, scope, model_digest):
    if not isinstance(records, list):
        raise ValueError("Control observations must be an array.")
    controls = []
    for record in records:
        if not isinstance(record, dict):
            raise ValueError("Invalid control observation.")
        risk = record.get("risk_id")
        if not isinstance(risk, str) or (risk not in COUNT_CHECKS and risk not in OTHER_CHECKS):
            raise ValueError("Unknown control observation risk.")
        if risk not in scope:
            continue
        facts = record.get("facts", {})
        if not isinstance(facts, dict):
            raise ValueError("A selected observation needs its fact fields.")
        result = evaluate(risk, facts, model_digest)
        if result is None:
            logging.getLogger(__name__).info("Incomplete control observation for %s", risk)
            continue
        findings, reason = result
        controls.append({"risk_id": risk, "id": record.get("id"), "artifact_uri": record.get("artifact_uri"),
                         "outcome": "finding" if findings else "observed", "reason": reason})
    return controls
