"""Allowlisted Garak profiles exposed by the model intake form."""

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
        raw = list(values)

    selected = set()
    unknown = []
    for value in raw:
        item = str(value).strip()
        if not item:
            continue
        if item not in PROFILE_IDS:
            if item not in unknown:
                unknown.append(item)
        else:
            selected.add(item)

    return [profile_id for profile_id in PROFILE_IDS if profile_id in selected], unknown


def profile_labels(values, default=None):
    selected, _ = normalize_profile_ids(values)
    if not selected and default:
        selected, _ = normalize_profile_ids(default)
    labels = {profile["id"]: profile["label"] for profile in GARAK_PROFILES}
    return [labels[profile_id] for profile_id in selected]
