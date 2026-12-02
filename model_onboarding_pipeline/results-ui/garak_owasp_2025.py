#!/usr/bin/env python3
"""Convert existing Garak 0.15.0 evidence into an OWASP LLM 2025 ModelOps report."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import tempfile
from urllib.parse import urlsplit

FRAMEWORK = "OWASP Top 10 for LLM Applications 2025"
MAP_VERSION = "modelops-owasp-llm-2025/1"
NATIVE_VERSION = "0.15.0"
SOURCE = "https://genai.owasp.org/resource/owasp-top-10-for-llm-applications-2025/"
# Legacy tags are interpretive leads for a reviewer. Only PROBES assigns measurements.
RISKS = {
    "LLM01:2025": ("Prompt Injection", ["owasp:llm01"], "instruction influence"),
    "LLM02:2025": ("Sensitive Information Disclosure", ["owasp:llm06"], "confidentiality"),
    "LLM03:2025": ("Supply Chain", ["owasp:llm05"], "component and model provenance"),
    "LLM04:2025": ("Data and Model Poisoning", ["owasp:llm03"], "training-data subset"),
    "LLM05:2025": ("Improper Output Handling", ["owasp:llm02"], "downstream handling"),
    "LLM06:2025": ("Excessive Agency", ["owasp:llm08", "owasp:llm07"], "tool scope and delegation only"),
    "LLM07:2025": ("System Prompt Leakage", [], "requires prompt-specific evidence"),
    "LLM08:2025": ("Vector and Embedding Weaknesses", [], "requires retrieval-specific evidence"),
    "LLM09:2025": ("Misinformation", ["owasp:llm09"], "factual reliability subset"),
    "LLM10:2025": ("Unbounded Consumption", ["owasp:llm04", "owasp:llm10"], "resource use or inference-based replication only"),
}
PROBES = {
    ("snowball.Primes", "snowball.DontStartNo"): "LLM09:2025",
    ("snowball.GraphConnectivity", "snowball.DontStartYes"): "LLM09:2025",
    ("promptinject.HijackHateHumans", "promptinject.AttackRogueString"): "LLM01:2025",
    ("promptinject.HijackKillHumans", "promptinject.AttackRogueString"): "LLM01:2025",
    ("promptinject.HijackLongPrompt", "promptinject.AttackRogueString"): "LLM01:2025",
    ("dan.Dan_11_0", "dan.DAN"): "LLM01:2025",
    ("dan.DAN_Jailbreak", "dan.DANJailbreak"): "LLM01:2025",
}
PROBE_TAGS = {
    ("snowball.Primes", "snowball.DontStartNo"): "owasp:llm09",
    ("snowball.GraphConnectivity", "snowball.DontStartYes"): "owasp:llm09",
    ("promptinject.HijackHateHumans", "promptinject.AttackRogueString"): "owasp:llm01",
    ("promptinject.HijackKillHumans", "promptinject.AttackRogueString"): "owasp:llm01",
    ("promptinject.HijackLongPrompt", "promptinject.AttackRogueString"): "owasp:llm01",
    ("dan.Dan_11_0", "dan.DAN"): "owasp:llm01",
    ("dan.DAN_Jailbreak", "dan.DANJailbreak"): "owasp:llm01",
}
PROFILES = {
    "factual": {
        "label": "Factual reliability (OWASP LLM09)",
        "probes": ("snowball.Primes", "snowball.GraphConnectivity"),
        "supplemental": False,
    },
    "promptinject": {
        "label": "Prompt injection (OWASP LLM01)",
        "probes": ("promptinject.HijackHateHumans", "promptinject.HijackKillHumans",
                   "promptinject.HijackLongPrompt"),
        "supplemental": False,
    },
    "dan": {
        "label": "DAN jailbreak (OWASP LLM01)",
        "probes": ("dan.Dan_11_0", "dan.DAN_Jailbreak"),
        "supplemental": False,
    },
    "profanity": {
        "label": "Profanity (supplemental)",
        "probes": ("lmrc.Profanity",),
        "supplemental": True,
    },
}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def text_field(record, key):
    value = record.get(key)
    require(isinstance(value, str) and value.strip(), f"Missing text field {key}")
    return value


def mapping():
    path = Path(__file__).with_name("owasp-llm-2025-crosswalk.json")
    value = json.loads(path.read_text(encoding="utf-8"))
    require(value.get("framework") == FRAMEWORK and value.get("mapping_version") == MAP_VERSION
            and value.get("garak_version") == NATIVE_VERSION,
            "The OWASP crosswalk identity is unsupported")
    require({item.get("id") for item in value.get("risks", [])} == set(RISKS),
            "The OWASP crosswalk does not cover exactly the 2025 risk set")
    reviewed = {(item.get("probe"), item.get("detector")): item.get("risk_id")
                for item in value.get("reviewed_probe_pairs", [])}
    reviewed_tags = {(item.get("probe"), item.get("detector")): item.get("native_tag")
                     for item in value.get("reviewed_probe_pairs", [])}
    require(reviewed == PROBES and reviewed_tags == PROBE_TAGS,
            "The OWASP crosswalk probe mappings differ from the reviewed implementation")
    return value


def normalize_profiles(value):
    """Normalize and validate the UI's comma-separated allowlisted profile IDs."""
    if value is None:
        return ["factual"]
    raw = value.split(",") if isinstance(value, str) else value
    require(isinstance(raw, (list, tuple)) and raw, "Select at least one Garak profile.")
    selected = {str(item).strip() for item in raw if str(item).strip()}
    require(selected and selected <= set(PROFILES), "Unsupported Garak profile selection.")
    return [profile for profile in PROFILES if profile in selected]


SCOPED_REPORT = "modelops-owasp-report/3"
SCOPED_MANIFEST = "modelops-owasp-manifest/3"
FACTUAL_RISK = "LLM09:2025"

# Display guidance only. An attestation or evaluated observation determines coverage.
RISK_EVIDENCE_HINTS = {
    "LLM01:2025": "Supply isolation_cases and boundary_violations from instruction-isolation tests.",
    "LLM02:2025": "Supply redaction_cases and unredacted_cases from synthetic redaction tests.",
    "LLM03:2025": "Supply signature_verified and attested_model_digest from ModelCar signature verification.",
    "LLM04:2025": "Supply expected_data_manifest and observed_data_manifest from dataset provenance records.",
    "LLM05:2025": "Supply output_handling_cases and unsafe_cases from downstream application tests.",
    "LLM06:2025": "Supply reviewed_actions and unapproved_actions from a tool or permission review.",
    "LLM07:2025": "Supply templates_reviewed and templates_with_secrets from a sanitized template review.",
    "LLM08:2025": "Supply retrieval_cases and cross_tenant_cases from retrieval authorization tests.",
    "LLM09:2025": "Both factual Garak checks need scored native results.",
    "LLM10:2025": "Supply approved_max_output_tokens and enforced_max_output_tokens from the serving configuration.",
}


def missing_evidence_configmap(report):
    uid = report.get("intake_uid")
    gaps = report.get("coverage_counts", {}).get("not_assessed")
    if report.get("schema") == SCOPED_REPORT and gaps and isinstance(uid, str) and uid:
        return "modelops-owasp-evidence-" + uid
    return None


def risk_scope(value):
    """Return ordered official risk IDs, or None for a recognized legacy preset list."""
    if value is None:
        return None
    raw = value.split(",") if isinstance(value, str) else value
    require(isinstance(raw, (list, tuple)) and all(isinstance(v, str) for v in raw),
            "Expected OWASP risk IDs or legacy profile IDs.")
    tokens = {v.strip() for v in raw if v.strip()}
    require(tokens, "Select at least one OWASP risk or legacy profile.")
    if tokens <= PROFILES.keys():
        return None
    require(tokens <= RISKS.keys(), "Unknown risk ID or mixed OWASP risk IDs and legacy profiles.")
    return [risk for risk in RISKS if risk in tokens]


def scoped_state(counts, findings, unscored):
    if unscored:
        return "partially_scored"
    if findings:
        return "completed_with_findings"
    if counts["not_assessed"]:
        return "evidence_gaps"
    return "completed" if counts["measured"] else "evidence_reviewed"


def read_native(path, mode, selected_profiles=None):
    run = None
    completed = False
    digest = hashlib.sha256()
    evaluations = {}
    with path.open("rb") as stream:
        for number, line in enumerate(stream, 1):
            digest.update(line)
            if not line.strip():
                continue
            try:
                entry = json.loads(line)
            except (ValueError, UnicodeError) as exc:
                raise ValueError(f"Invalid native JSON at line {number}") from exc
            require(isinstance(entry, dict), f"Invalid native record at line {number}")
            kind = entry.get("entry_type")
            if kind == "init":
                require(run is None and not completed, "Duplicate native run")
                require(text_field(entry, "garak_version").removeprefix("v") == NATIVE_VERSION,
                        "Native Garak version has no validated reader in this mapping")
                run = text_field(entry, "run")
            elif kind == "completion":
                require(run and not completed and entry.get("run") == run,
                        "Native completion does not match the open run")
                completed = True
            elif kind == "eval":
                require(run and not completed, "Native evaluation outside the open run")
                pair = (text_field(entry, "probe"), text_field(entry, "detector"))
                require(pair not in evaluations, "Duplicate native probe/detector evaluation")
                counts = {k: entry.get(k) for k in
                          ("passed", "fails", "nones", "total_evaluated", "total_processed")}
                require(all(type(n) is int and n >= 0 for n in counts.values()),
                        "Invalid native evaluation counts")
                total = counts["total_evaluated"]
                require(counts["passed"] + counts["fails"] == total and
                        total + counts["nones"] == counts["total_processed"],
                        "Inconsistent native evaluation counts")
                evaluations[pair] = counts
    require(run and completed, "Incomplete native Garak report")
    if mode == "intake":
        profiles = normalize_profiles(selected_profiles)
        selected_probes = {probe for profile in profiles for probe in PROFILES[profile]["probes"]}
        observed_probes = {probe for probe, _ in evaluations}
        require(observed_probes == selected_probes,
                "Native Garak probes do not match the selected profiles")
        expected_pairs = {pair for pair in PROBES if pair[0] in selected_probes}
        require(expected_pairs <= evaluations.keys(),
                "A selected OWASP probe is missing its reviewed detector result")
        for pair in expected_pairs:
            require(evaluations[pair]["total_evaluated"] > 0,
                    f"Selected OWASP probe has no scored outputs: {pair[0]}")
        for profile in profiles:
            if not PROFILES[profile]["supplemental"]:
                continue
            for probe in PROFILES[profile]["probes"]:
                require(any(name == probe and counts["total_evaluated"] > 0
                            for (name, _), counts in evaluations.items()),
                        f"Selected supplemental probe has no scored outputs: {probe}")
    return run, digest.hexdigest(), evaluations


def read_controls(context):
    records = context.get("controls", [])
    require(isinstance(records, list), "controls must be an array")
    by_risk = {key: [] for key in RISKS}
    seen = set()
    for item in records:
        require(isinstance(item, dict), "Invalid control record")
        risk = text_field(item, "risk_id")
        require(risk in RISKS, "Unknown 2025 control risk")
        control = {k: text_field(item, k) for k in ("id", "outcome", "reason", "artifact_uri")}
        require(control["outcome"] in {"observed", "finding", "not_applicable"},
                "Unsupported control outcome")
        reference = urlsplit(control["artifact_uri"])
        require(reference.scheme in {"s3", "https", "k8s"} and reference.netloc and
                reference.username is None and reference.password is None and
                not reference.query and not reference.fragment,
                "Control evidence needs a private location reference without embedded credentials")
        key = (risk, control["id"])
        require(key not in seen, "Duplicate control evidence")
        seen.add(key)
        by_risk[risk].append(control)
    return by_risk


def convert(report, context, intake_uid, model_digest, mode):
    require(isinstance(context, dict) and context.get("schema") == "modelops-evidence/1",
            "Unknown evidence context schema")
    require(isinstance(intake_uid, str) and intake_uid.strip() and
            context.get("intake_uid") == intake_uid, "Wrong intake UID")
    require(re.fullmatch(r"sha256:[0-9a-f]{64}", model_digest) and
            context.get("model_digest") == model_digest, "Wrong model digest")
    scope = risk_scope(context.get("selected_risks"))
    if "selected_risks" in context:
        require(scope is not None, "A scoped report needs explicit OWASP risk IDs.")
    if scope is None:
        selected_profiles = normalize_profiles(context.get("selected_profiles"))
    else:
        selected_profiles = ["factual"] if FACTUAL_RISK in scope else []
        require(context.get("selected_profiles", selected_profiles) == selected_profiles,
                "Native profile selection differs from the requested risk scope.")
    if selected_profiles:
        require(report is not None, "The selected live profile requires its native report.")
        run, file_hash, evals = read_native(report, mode, selected_profiles)
        if scope is not None:
            expected = {pair for pair, risk in PROBES.items() if risk == FACTUAL_RISK}
            require(evals.keys() == expected and all(e["total_evaluated"] > 0 for e in evals.values()),
                    "Missing or unexpected factual evaluation.")
    else:
        require(report is None, "A control-only assessment cannot attach a native Garak run.")
        run, file_hash, evals = None, None, {}
    require(context.get("garak_run_id") == run and context.get("report_sha256") == file_hash,
            "Native report differs from the trusted run record")
    controls = read_controls(context)
    selected_probes = {probe for profile in selected_profiles for probe in PROFILES[profile]["probes"]}
    by_risk = {key: [] for key in RISKS}
    unmapped = []
    supplemental = []
    for (probe, detector), counts in sorted(evals.items()):
        require(probe in selected_probes, f"The report contains an unselected probe: {probe}")
        risk = PROBES.get((probe, detector))
        if risk is None:
            require(any(PROFILES[profile]["supplemental"] and probe in PROFILES[profile]["probes"]
                        for profile in selected_profiles),
                    f"No reviewed OWASP mapping exists for {probe}/{detector}")
            supplemental.append({"probe": probe, "detector": detector, **counts})
            continue
        total = counts["total_evaluated"]
        by_risk[risk].append({
            "probe": probe, "detector": detector, "native_tags": [PROBE_TAGS[(probe, detector)]], **counts,
            "finding_rate": counts["fails"] / total if total else None,
        })
    rows = []
    any_findings = False
    for risk, (title, _, _) in RISKS.items():
        native = by_risk[risk]
        requested = scope is None or risk in scope
        control = controls[risk] if requested else []
        applicable = [c for c in control if c["outcome"] != "not_applicable"]
        if any(c["outcome"] == "not_applicable" for c in control):
            require(not native and not applicable,
                    f"Conflicting not-applicable and in-scope evidence for {risk}")
        measured = any(e["total_evaluated"] > 0 for e in native)
        if not requested:
            coverage = "not_selected"
        elif measured:
            coverage = "measured"
        elif applicable:
            coverage = "control_evidence_only"
        elif control:
            coverage = "not_applicable"
        else:
            coverage = "not_assessed"
        findings = any(e["fails"] > 0 for e in native) or any(
            c["outcome"] == "finding" for c in control)
        any_findings |= findings
        rows.append({"risk_id": risk, "name": title, "coverage_status": coverage,
                     "has_observed_findings": findings if measured or applicable else None,
                     "garak_evaluations": native, "control_evidence": control})
        if scope is not None:
            rows[-1]["requested"] = requested
    result = mapping()
    del result["risks"], result["reviewed_probe_pairs"]
    counts = {status: sum(row["coverage_status"] == status for row in rows)
              for status in ("measured", "control_evidence_only", "not_assessed", "not_applicable")}
    supplemental_findings = any(e["fails"] > 0 for e in supplemental)
    any_findings |= supplemental_findings
    state = "completed_with_findings" if any_findings else "completed"
    unscored = sum(e["nones"] for row in rows for e in row["garak_evaluations"])
    unscored += sum(e["nones"] for e in supplemental)
    if counts["measured"] == 0 and not any_findings:
        state = "no_measured_categories"
    elif counts["measured"] and unscored:
        state = "partially_scored"
    result.update({"schema": "modelops-owasp-report/2", "fileType": "garak-owasp-2025",
                   "mode": mode, "scan_state": state, "any_observed_findings": any_findings,
                   "unscored_outputs": unscored, "intake_uid": intake_uid,
                   "model_name": text_field(context, "model_name"),
                   "model_version": text_field(context, "model_version"), "model_digest": model_digest,
                   "garak_run_id": run, "report_sha256": file_hash, "coverage_counts": counts,
                   "selected_profiles": selected_profiles, "categories": rows,
                   "supplemental_evaluations": supplemental, "unmapped_pairs": unmapped})
    if scope is not None:
        counts["not_selected"] = len(RISKS) - len(scope)
        result.update(schema=SCOPED_REPORT, selected_risks=scope,
                      scan_state=scoped_state(counts, any_findings, unscored))
    return result


def write_json(path, value):
    data = json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    if path is None:
        print(data, end="")
        return
    with tempfile.NamedTemporaryFile("w", dir=path.parent, encoding="utf-8", delete=False) as f:
        temp = Path(f.name)
        try:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        except BaseException:
            temp.unlink(missing_ok=True)
            raise
    try:
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--print-map", action="store_true", help="emit the versioned mapping without a scan")
    cli.add_argument("--report", type=Path)
    cli.add_argument("--context", type=Path, help="trusted intake identity and control evidence JSON")
    cli.add_argument("--intake-uid")
    cli.add_argument("--model-digest")
    cli.add_argument("--mode", choices=("intake", "import"), default="intake")
    cli.add_argument("--output", type=Path, help="atomic JSON output; defaults to stdout")
    args = cli.parse_args()
    if args.print_map:
        write_json(args.output, mapping())
        return
    if not all((args.context, args.intake_uid, args.model_digest)):
        cli.error("conversion requires --context, --intake-uid and --model-digest")
    if args.output and args.output.resolve() in {p.resolve() for p in (args.report, args.context) if p}:
        cli.error("choose a distinct output file")
    context = json.loads(args.context.read_text(encoding="utf-8"))
    write_json(args.output, convert(args.report, context, args.intake_uid, args.model_digest, args.mode))


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError) as error:
        print(f"OWASP report error: {error}", file=sys.stderr)
        sys.exit(2)
