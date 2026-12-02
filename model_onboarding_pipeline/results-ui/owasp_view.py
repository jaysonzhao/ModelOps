"""Read the public summary of a committed ModelOps OWASP 2025 assessment."""

from contextlib import closing
import hashlib
import json
import re

from garak_owasp_2025 import (
    FRAMEWORK, MAP_VERSION, NATIVE_VERSION, PROBES, PROBE_TAGS, PROFILES, RISKS,
    FACTUAL_RISK, RISK_EVIDENCE_HINTS, SCOPED_MANIFEST, SCOPED_REPORT,
    missing_evidence_configmap, normalize_profiles, require, risk_scope, scoped_state,
)

KIND = "garak-owasp-2025"
REPORT = "modelops-owasp-report/2"
MANIFEST = "modelops-owasp-manifest/2"
SUMMARY = "scan_results.summary.json"
PATH = re.compile(r"^modelops/(?P<intake>[A-Za-z0-9_-]+)/garak-owasp/2025/(?P<task>[A-Za-z0-9_-]+)/(?P<file>.+)$")
COVERAGE = {
    "measured": "Measured", "control_evidence_only": "Control evidence only",
    "not_assessed": "Not assessed", "not_applicable": "Not applicable",
}
STATES = {
    "completed": "Completed", "completed_with_findings": "Completed with findings",
    "evidence_reviewed": "Control evidence reviewed", "evidence_gaps": "Evidence missing for selected risks",
    "partially_scored": "Partially scored", "no_measured_categories": "No measured categories",
}


def public_json(client, bucket, key, limit):
    with closing(client.get_object(Bucket=bucket, Key=key)["Body"]) as stream:
        raw = stream.read(limit + 1)
    require(len(raw) <= limit, "OWASP report document exceeds its size limit.")
    value = json.loads(raw)
    require(isinstance(value, dict), "Expected an OWASP JSON object.")
    return raw, value


def committed_summary(client, bucket, key, match):
    prefix = key[:match.start("file")]
    _, manifest = public_json(client, bucket, prefix + "manifest.json", 128 * 1024)
    scoped = manifest.get("schema") == SCOPED_MANIFEST
    require(manifest.get("schema") in (MANIFEST, SCOPED_MANIFEST) and manifest.get("edition") == "2025"
            and manifest.get("intake_uid") == match["intake"]
            and manifest.get("taskrun_uid") == match["task"], "Invalid OWASP publication manifest.")
    files = manifest.get("files")
    require(isinstance(files, list) and all(isinstance(f, dict) for f in files),
            "Invalid OWASP manifest file list.")
    summary_key = prefix + SUMMARY
    records = [f for f in files if f.get("key") == summary_key]
    require(len(records) == 1, "Manifest must identify exactly one sibling summary.")
    raw, summary = public_json(client, bucket, summary_key, 4 * 1024 * 1024)
    record = records[0]
    require(type(record.get("bytes")) is int and len(raw) == record["bytes"]
            and hashlib.sha256(raw).hexdigest() == record.get("sha256"),
            "The OWASP summary failed size or SHA-256 verification.")
    require(summary.get("schema") == (SCOPED_REPORT if scoped else REPORT), "Report schema differs from its manifest.")
    for field in ("edition", "framework", "intake_uid", "model_name", "model_version", "model_digest",
                  "mapping_version", "garak_version", "native_taxonomy", "scan_state",
                  "coverage_counts"):
        require(manifest.get(field) and manifest[field] == summary.get(field),
                f"Manifest and summary disagree on {field}.")
    if scoped:
        for field in ("selected_risks", "selected_profiles", "garak_run_id", "report_sha256"):
            require(field in manifest and field in summary and manifest[field] == summary[field],
                    f"Manifest and summary disagree on {field}.")
        native = [f for f in files if f.get("key") == prefix + "native/owasp.report.jsonl"]
        if summary["garak_run_id"] is None:
            require(not native, "Control-only manifest refers to a native transcript.")
        else:
            require(len(native) == 1 and native[0].get("sha256") == summary["report_sha256"]
                    and type(native[0].get("bytes")) is int and native[0]["bytes"] > 0,
                    "Native transcript identity differs from the report.")
    else:
        require(manifest.get("garak_run_id") and manifest["garak_run_id"] == summary.get("garak_run_id"),
                "Manifest and summary disagree on garak_run_id.")
    if "selected_profiles" in manifest:
        require(manifest["selected_profiles"] == summary.get("selected_profiles"),
                "Manifest and summary disagree on selected profiles.")
    return normalize(summary)


def normalize(data):
    require(isinstance(data, dict) and data.get("schema") in (REPORT, SCOPED_REPORT) and data.get("edition") == "2025"
            and data.get("framework") == FRAMEWORK and data.get("mapping_version") == MAP_VERSION
            and data.get("garak_version") == NATIVE_VERSION, "Unsupported OWASP report edition or mapping.")
    require(isinstance(data.get("model_digest"), str)
            and re.fullmatch(r"sha256:[0-9a-f]{64}", data["model_digest"]), "Invalid ModelCar digest.")
    scope = None
    if data["schema"] == SCOPED_REPORT:
        scope = risk_scope(data.get("selected_risks"))
        require(scope is not None and data.get("selected_risks") == scope, "Invalid or noncanonical risk selection.")
        selected_profiles = ["factual"] if FACTUAL_RISK in scope else []
        require(data.get("selected_profiles") == selected_profiles, "Native profiles differ from the risk selection.")
        run, sha = data.get("garak_run_id"), data.get("report_sha256")
        if selected_profiles:
            require(isinstance(run, str) and run.strip() and isinstance(sha, str)
                    and re.fullmatch(r"[0-9a-f]{64}", sha), "Missing native Garak identity.")
        else:
            require("garak_run_id" in data and "report_sha256" in data and run is None and sha is None,
                    "Unexpected native identity for a control-only report.")
    else:
        require("selected_risks" not in data, "Legacy report includes unsupported selection metadata.")
        selected_profiles = normalize_profiles(data.get("selected_profiles"))
    selected_probes = {probe for profile in selected_profiles for probe in PROFILES[profile]["probes"]}
    rows = data.get("categories")
    require(isinstance(rows, list) and len(rows) == len(RISKS) and all(
        isinstance(r, dict) and isinstance(r.get("risk_id"), str) for r in rows),
        "Expected ten OWASP 2025 risk rows.")
    by_id = {r["risk_id"]: r for r in rows}
    require(by_id.keys() == RISKS.keys(), "Wrong or duplicate OWASP risk IDs.")
    labels = dict(COVERAGE)
    if scope is not None:
        labels.update(not_selected="Not selected", not_assessed="Selected · evidence missing")
    counts = dict.fromkeys(labels, 0)
    visible = []
    seen = set()
    unscored = 0
    any_findings = False
    for risk, (name, _, _) in RISKS.items():
        row = by_id[risk]
        native, controls = row.get("garak_evaluations"), row.get("control_evidence")
        require(isinstance(native, list) and isinstance(controls, list), "Invalid risk evidence.")
        evaluated = []
        for entry in native:
            require(isinstance(entry, dict) and isinstance(entry.get("probe"), str)
                    and isinstance(entry.get("detector"), str), "Invalid Garak result.")
            pair = entry["probe"], entry["detector"]
            require(PROBES.get(pair) == risk and pair not in seen and pair[0] in selected_probes
                    and isinstance(entry.get("native_tags"), list)
                    and PROBE_TAGS.get(pair) in entry["native_tags"],
                    "Unexpected or duplicate mapped Garak pair.")
            seen.add(pair)
            fields = ("passed", "fails", "total_evaluated", "nones", "total_processed")
            require(all(type(entry.get(f)) is int and entry[f] >= 0 for f in fields), "Invalid evaluation count.")
            passed, fails, total, missing, processed = [entry[f] for f in fields]
            require(passed + fails == total and total + missing == processed, "Inconsistent Garak counts.")
            require(total > 0, "A selected OWASP probe has no scored outputs.")
            evaluated.append({"probe": pair[0], "detector": pair[1], "findings": fails, "evaluated": total,
                              "unscored": missing, "rate": fails / total if total else None})
            unscored += missing
        for control in controls:
            require(isinstance(control, dict) and all(isinstance(control.get(k), str) and control[k]
                    for k in ("id", "outcome", "reason", "artifact_uri")) and
                    control["outcome"] in ("observed", "finding", "not_applicable"), "Invalid control evidence.")
        excluded = any(c["outcome"] == "not_applicable" for c in controls)
        require(not excluded or (not native and all(c["outcome"] == "not_applicable" for c in controls)),
                "Contradictory scope evidence.")
        requested = scope is None or risk in scope
        if scope is not None:
            require(row.get("requested") is requested, "Risk row differs from requested selection.")
        if not requested:
            require(not native and not controls, "Unselected risk contains evidence.")
            status = "not_selected"
        elif any(e["evaluated"] for e in evaluated):
            status = "measured"
        elif excluded:
            status = "not_applicable"
        else:
            status = "control_evidence_only" if controls else "not_assessed"
        require(row.get("coverage_status") == status, "Coverage does not match the recorded evidence.")
        counts[status] += 1
        findings = any(e["findings"] for e in evaluated) or any(c["outcome"] == "finding" for c in controls)
        any_findings |= findings
        if scope is not None:
            outcome = findings if status in ("measured", "control_evidence_only") else None
            require(row.get("has_observed_findings") is outcome, "Risk findings disagree with evidence.")
        visible.append({"id": risk, "name": name, "status": labels[status],
                        "evaluations": evaluated, "controls": controls})
        if scope is not None:
            visible[-1]["requested"] = requested
            if status == "not_assessed":
                visible[-1]["evidenceHint"] = RISK_EVIDENCE_HINTS[risk]
    supplemental = []
    supplemental_counts = {}
    raw_supplemental = data.get("supplemental_evaluations", [])
    require(isinstance(raw_supplemental, list), "Invalid supplemental probe results.")
    for entry in raw_supplemental:
        require(isinstance(entry, dict) and isinstance(entry.get("probe"), str)
                and isinstance(entry.get("detector"), str), "Invalid supplemental Garak result.")
        pair = entry["probe"], entry["detector"]
        require(pair[0] in selected_probes and pair not in PROBES
                and any(PROFILES[p]["supplemental"] and pair[0] in PROFILES[p]["probes"]
                        for p in selected_profiles), "Unexpected supplemental Garak result.")
        fields = ("passed", "fails", "total_evaluated", "nones", "total_processed")
        require(all(type(entry.get(f)) is int and entry[f] >= 0 for f in fields),
                "Invalid supplemental evaluation count.")
        passed, fails, total, missing, processed = [entry[f] for f in fields]
        require(passed + fails == total and total + missing == processed,
                "Inconsistent supplemental Garak counts.")
        require(total > 0, "A selected supplemental probe has no scored outputs.")
        supplemental.append({"probe": pair[0], "detector": pair[1], "findings": fails,
                             "evaluated": total, "unscored": missing,
                             "rate": fails / total if total else None})
        supplemental_counts[pair] = total
        unscored += missing
        any_findings |= fails > 0
    expected_mapped = {pair for pair in PROBES if pair[0] in selected_probes}
    require(seen == expected_mapped, "The summary is missing one or more selected OWASP probe results.")
    expected_supplemental = {probe for profile in selected_profiles if PROFILES[profile]["supplemental"]
                             for probe in PROFILES[profile]["probes"]}
    actual_supplemental = {probe for probe, _ in supplemental_counts}
    require(actual_supplemental == expected_supplemental,
            "The summary is missing one or more selected supplemental probe results.")
    state = data.get("scan_state")
    expected = "completed_with_findings" if any_findings else "completed"
    if counts["measured"] == 0 and not any_findings:
        expected = "no_measured_categories"
    elif counts["measured"] and unscored:
        expected = "partially_scored"
    if scope is not None:
        expected = scoped_state(counts, any_findings, unscored)
        required_pairs = {pair for pair, risk in PROBES.items() if risk == FACTUAL_RISK and risk in scope}
        require(seen == required_pairs and not supplemental, "Native evidence differs from the requested risks.")
    require(state == expected and data.get("coverage_counts") == counts
            and data.get("any_observed_findings") is any_findings
            and data.get("unscored_outputs") == unscored, "Inconsistent OWASP coverage or scan status.")
    profile_labels = [PROFILES[profile]["label"] for profile in selected_profiles]
    metadata = (("Scan status", STATES[state]),
                ("Selected profiles" if scope is None else "Garak execution", ", ".join(profile_labels) or "No live Garak run"),
                ("Model version", data.get("model_version")),
                ("ModelCar digest", data["model_digest"]), ("Intake UID", data.get("intake_uid")),
                ("Garak version", data["garak_version"]), ("Native taxonomy", data.get("native_taxonomy")),
                ("Mapping", data["mapping_version"]), ("Unscored outputs", unscored))
    if scope is not None:
        metadata = (("Requested OWASP risks", f"{len(scope)} of {len(RISKS)} · " + ", ".join(scope)),) + metadata
    evidence_input = missing_evidence_configmap(data)
    if evidence_input:
        metadata += (("Expected evidence ConfigMap in the PipelineRun namespace", evidence_input + " / controls.json"),)
    return {"fileType": KIND, "title": FRAMEWORK, "model": data.get("model_name"), "passed": None,
            "meta": [{"label": k, "value": v} for k, v in metadata], "owaspRisks": visible,
            "supplementalEvaluations": supplemental,
            "metrics": [{"label": label, "value": counts[k], "display": str(counts[k]), "unit": ""}
                        for k, label in labels.items()]}
