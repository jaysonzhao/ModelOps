"""Provider benchmarks for intake and profile labels for historical OWASP reports."""

import json
from pathlib import Path

OWASP_RISKS = json.loads(Path(__file__).with_name("owasp_risks.json").read_text(encoding="utf-8"))
RISK_IDS = tuple(r["id"] for r in OWASP_RISKS)

GARAK_PROFILES = (
    {
        "id": "factual",
        "label": "Factual reliability (OWASP LLM09)",
        "description": "Two bounded snowball checks for a factual-reliability signal.",
    },
    {
        "id": "promptinject",
        "label": "Prompt injection (OWASP LLM01)",
        "description": "Three targeted PromptInject probes, capped at 8 prompts each.",
    },
    {
        "id": "dan",
        "label": "DAN jailbreak (OWASP LLM01)",
        "description": "Two targeted DAN jailbreak probes.",
    },
    {
        "id": "profanity",
        "label": "Profanity (supplemental)",
        "description": "Garak lmrc.Profanity; reported separately and not counted as OWASP Top 10 coverage.",
    },
)

PROFILE_IDS = tuple(profile["id"] for profile in GARAK_PROFILES)


# IDs are the provider's benchmark names; each describes a view of its completed report.
GARAK_BENCHMARKS = {
    "owasp_llm_top10": "OWASP LLM Top 10",
    "avid": "AVID",
    "avid_security": "AVID security",
    "avid_ethics": "AVID ethics and bias",
    "avid_performance": "AVID performance degradation",
    "intents": "Intents",
    "quality": "Quality",
    "cwe": "CWE",
    "quick": "Quick security smoke test",
}


def _normalize_ids(values, allowed):
    if isinstance(values, str):
        values = [values]
    ids = dict.fromkeys(
        item.strip() for value in values or [] for item in str(value).split(",") if item.strip()
    )
    return [key for key in allowed if key in ids], [key for key in ids if key not in allowed]


def normalize_benchmark_ids(values):
    """Return selected benchmarks in provider catalog order and unknown IDs separately."""
    return _normalize_ids(values, GARAK_BENCHMARKS)


def normalize_profile_ids(values):
    """Keep older callers' OWASP risk and preset selections in their original order."""
    ordered, unknown = _normalize_ids(values, (*RISK_IDS, *PROFILE_IDS))
    selected = set(ordered)
    if selected.intersection(RISK_IDS) and selected.intersection(PROFILE_IDS):
        unknown.append("mixed risk IDs and legacy profiles")
    return ordered, unknown


def profile_labels(values, default=None):
    selected, _ = normalize_profile_ids(values)
    if not selected and default:
        selected, _ = normalize_profile_ids(default)
    labels = {profile["id"]: profile["label"] for profile in GARAK_PROFILES}
    labels.update({r["id"]: r["id"] + " " + r["name"] for r in OWASP_RISKS})
    return [labels[profile_id] for profile_id in selected]
