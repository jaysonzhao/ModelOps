"""Allowlisted Garak profiles exposed by the model intake form."""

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


def normalize_profile_ids(values):
    """Return known profile IDs in UI order, plus any unrecognized values."""
    if values is None:
        raw = []
    elif isinstance(values, str):
        raw = values.split(",")
    else:
        raw = [item for value in values for item in str(value).split(",")]

    selected = set()
    unknown = []
    for value in raw:
        item = str(value).strip()
        if not item:
            continue
        if item not in RISK_IDS and item not in PROFILE_IDS:
            if item not in unknown:
                unknown.append(item)
        else:
            selected.add(item)

    if selected.intersection(RISK_IDS) and selected.intersection(PROFILE_IDS):
        unknown.append("mixed risk IDs and legacy profiles")
    return [key for key in (*RISK_IDS, *PROFILE_IDS) if key in selected], unknown


def profile_labels(values, default=None):
    selected, _ = normalize_profile_ids(values)
    if not selected and default:
        selected, _ = normalize_profile_ids(default)
    labels = {profile["id"]: profile["label"] for profile in GARAK_PROFILES}
    labels.update({r["id"]: r["id"] + " " + r["name"] for r in OWASP_RISKS})
    return [labels[profile_id] for profile_id in selected]
