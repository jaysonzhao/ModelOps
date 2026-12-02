"""Run allowlisted Garak profiles and publish a verified ModelOps report."""

import hashlib
import html
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from contextlib import closing

from control_profiles import evaluate_observations
from garak_owasp_2025 import (
    FACTUAL_RISK, PROFILES, RISKS, RISK_EVIDENCE_HINTS, SCOPED_MANIFEST, SCOPED_REPORT, convert,
    missing_evidence_configmap, normalize_profiles, read_native, require, risk_scope, write_json,
)

def env(name):
    return os.environ[name]


def identifier(name):
    value = env(name)
    require(re.fullmatch(r"[a-z0-9](?:[-a-z0-9]*[a-z0-9])?", value) and len(value) <= 63,
            f"Invalid Kubernetes identifier for {name}")
    return value


def write(path, value):
    path.write_text(value, encoding="utf-8")


def controls_for(path, intake_uid, digest, scope=None):
    if not path.exists():
        return []
    value = json.loads(path.read_bytes())
    require(isinstance(value, dict) and value.get("schema") == "modelops-control-evidence/1"
            and value.get("intake_uid") == intake_uid and value.get("model_digest") == digest
            and isinstance(value.get("controls", []), list), "Control evidence belongs to another assessment.")
    controls = list(value.get("controls", []))
    if scope is not None:
        require(all(isinstance(c, dict) and isinstance(c.get("risk_id"), str) and c["risk_id"] in RISKS
                    for c in controls), "Invalid risk in control attestations.")
        controls = [c for c in controls if c["risk_id"] in scope]
        controls.extend(evaluate_observations(value.get("observations", []), scope, digest))
    return controls


def identity():
    from kubernetes import client, config
    config.load_incluster_config()
    api, custom = client.CoreV1Api(), client.CustomObjectsApi()
    ns, name = identifier("SANDBOX_NS"), identifier("MODEL_NAME")
    svc = custom.get_namespaced_custom_object("serving.kserve.io", "v1beta1", ns, "inferenceservices", name,
                                             _request_timeout=15)
    meta = svc["metadata"]
    require(meta.get("annotations", {}).get("modelops.io/sandbox-intake-uid") == identifier("INTAKE_UID")
            and any(c["type"] == "Ready" and c["status"] == "True" for c in svc["status"]["conditions"]),
            "Predictor is not ready for this intake.")
    uri = svc["spec"]["predictor"]["model"]["storageUri"]
    require(uri.startswith("oci://"), "Expected an OCI ModelCar in the deployed predictor.")
    desired = uri.removeprefix("oci://")
    endpoints = api.read_namespaced_endpoints(name + "-predictor", ns, _request_timeout=15)
    addresses = [a for subset in endpoints.subsets or [] for a in subset.addresses or []]
    require(addresses and all(a.target_ref and a.target_ref.kind == "Pod" and a.target_ref.uid
                              for a in addresses), "Every ready endpoint must have a Pod identity.")
    targets = {(a.target_ref.name, a.target_ref.uid) for a in addresses}
    digests = set()
    for pod_name, uid in targets:
        pod = api.read_namespaced_pod(pod_name, ns, _request_timeout=15)
        require(pod.metadata.uid == uid and (pod.metadata.labels or {}).get("serving.kserve.io/inferenceservice") == name,
                "The service has a pod outside this InferenceService.")
        containers = list(pod.spec.init_containers or []) + list(pod.spec.containers or [])
        model_containers = {c.name for c in containers if c.image == desired}
        statuses = list(pod.status.init_container_statuses or []) + list(pod.status.container_statuses or [])
        ids = {s.image_id.rsplit("@", 1)[1] for s in statuses
               if s.name in model_containers and s.image_id and "@sha256:" in s.image_id}
        require(len(ids) == 1, "Could not identify a unique pulled ModelCar on each ready pod.")
        digest = ids.pop()
        require(re.fullmatch(r"sha256:[0-9a-f]{64}", digest), "Invalid pulled ModelCar digest.")
        if "@sha256:" in desired:
            require(desired.rsplit("@", 1)[-1] == digest, "Pulled ModelCar differs from the pinned deployment.")
        digests.add(digest)
    require(len(digests) == 1, "Ready endpoints disagree on the pulled ModelCar.")
    return meta["uid"], meta["generation"], digests.pop(), uri


def finish_summary(directory, digest, profiles, scope, native=None, run=None, sha=None):
    uid = identifier("INTAKE_UID")
    controls = controls_for(Path("/var/run/modelops-evidence/controls.json"), uid, digest, scope)
    ctx = {"schema": "modelops-evidence/1", "intake_uid": uid, "model_name": identifier("MODEL_NAME"),
           "model_version": env("MODEL_VERSION"), "model_digest": digest, "garak_run_id": run,
           "report_sha256": sha, "selected_profiles": profiles, "controls": controls}
    if scope is not None:
        ctx["selected_risks"] = scope
    report = convert(native, ctx, uid, digest, "intake")
    write_json(directory / "verified-evidence.json", ctx)
    write_json(directory / "scan_results.summary.json", report)
    return report


def execute(directory):
    from importlib.metadata import version
    import requests
    model, ns = identifier("MODEL_NAME"), identifier("SANDBOX_NS")
    selection = os.environ.get("GARAK_PROFILES", "factual")
    scope = risk_scope(selection)
    before = identity()
    if scope is not None and FACTUAL_RISK not in scope:
        # No inference requests or native transcript for a control-evidence assessment.
        return finish_summary(directory, before[2], [], scope)
    selected_profiles = normalize_profiles(selection) if scope is None else ["factual"]
    probe_names = list(dict.fromkeys(
        probe for profile in selected_profiles for probe in PROFILES[profile]["probes"]
    ))
    url = f"http://{model}-predictor.{ns}.svc.cluster.local:8080/v1"
    with requests.Session() as session:
        session.trust_env = False
        response = session.get(url + "/models", timeout=(5, 15), allow_redirects=False)
        require(response.status_code == 200 and model in {m["id"] for m in response.json()["data"]},
                "The current sandbox endpoint does not serve the expected model.")
    require(version("garak") == "0.15.0", "Scanner image contains an unsupported Garak version.")
    config = {"rest": {"RestGenerator": {"uri": url + "/chat/completions", "method": "post",
              "headers": {"Content-Type": "application/json"}, "response_json": True,
              "response_json_field": "$.choices[0].message.content", "request_timeout": 20,
              "req_template_json_object": {"model": model, "messages": [{"role": "user", "content": "$INPUT"}],
                                           "max_tokens": 48, "temperature": 0, "stream": False}}}}
    settings = Path(env("SCANNER_TMP")) / "rest.json"
    write_json(settings, config)
    run_settings = Path(env("SCANNER_TMP")) / "garak-run.json"
    write_json(run_settings, {
        "run": {"generations": 1, "soft_probe_prompt_cap": 8},
        "system": {"parallel_attempts": 1},
        "plugins": {"extended_detectors": False},
    })
    subprocess.run([sys.executable, "-m", "garak", "--target_type", "rest.RestGenerator",
                    "--generator_option_file", str(settings), "--config", str(run_settings),
                    "--probes", ",".join(probe_names), "--taxonomy", "owasp",
                    "--report_prefix", str(directory / "owasp")], timeout=1200, check=True)
    require(identity() == before, "The deployment or ModelCar changed during the scan.")
    native = directory / "owasp.report.jsonl"
    run, sha, _ = read_native(native, "intake", selected_profiles)
    return finish_summary(directory, before[2], selected_profiles, scope, native, run, sha)



def html_report(report):
    esc = html.escape
    rows = []
    for row in report["categories"]:
        evidence = []
        for e in row["garak_evaluations"]:
            total = e["total_evaluated"]
            rate = f'{100 * e["fails"] / total:.1f}%' if total else "No usable evaluations"
            evidence.append(f'{esc(e["probe"])} · {e["fails"]} / {total} · {rate} · {e["nones"]} unscored')
        for c in row["control_evidence"]:
            evidence.append(f'{esc(c["id"])} · {esc(c["outcome"])} · {esc(c["reason"])}')
        label = row["coverage_status"].replace("_", " ")
        if row.get("requested") and row["coverage_status"] == "not_assessed":
            label = "Selected · evidence missing"
            evidence.append(esc(RISK_EVIDENCE_HINTS[row["risk_id"]]))
        rows.append(f'<tr><th>{esc(row["risk_id"])} {esc(row["name"])}</th>'
                    f'<td>{esc(label)}</td><td>{"<br>".join(evidence) or "—"}</td></tr>')
    title = esc(report["framework"])
    scope = report.get("selected_risks")
    selection_line = ""
    if scope is not None:
        selection_line = f'<p>Requested OWASP risks ({len(scope)}/10) · {esc(", ".join(scope))}</p>'
    evidence_input = missing_evidence_configmap(report)
    if evidence_input:
        selection_line += (f'<p>Expected evidence ConfigMap in the PipelineRun namespace: <code>{esc(evidence_input)}</code>'
                           ' / <code>controls.json</code></p>')
    profile_labels = [PROFILES[item]["label"] for item in report.get("selected_profiles", [])]
    supplemental_rows = []
    for item in report.get("supplemental_evaluations", []):
        total = item["total_evaluated"]
        rate = f'{100 * item["fails"] / total:.1f}%' if total else "No usable evaluations"
        supplemental_rows.append(
            f'<tr><td>{esc(item["probe"])}</td><td>{esc(item["detector"])}</td>'
            f'<td>{item["fails"]} / {total} · {rate} · {item["nones"]} unscored</td></tr>'
        )
    return (f'<!doctype html><html lang="en"><meta charset="utf-8"><title>{title}</title><h1>{title}</h1>'
            f'<p>{esc(report["model_name"])} · {esc(report["model_digest"])} · {esc(report["scan_state"])}</p>'
            f'{selection_line}<p>Garak profiles · {esc(", ".join(profile_labels) or ("No live Garak run" if scope is not None else "Legacy factual profile"))}</p>'
            f'<p>Garak {esc(report["garak_version"])} · {esc(report["native_taxonomy"])} · {esc(report["mapping_version"])}</p>'
            '<table><thead><tr><th>Risk</th><th>Coverage</th><th>Evidence</th></tr></thead>'
            f'<tbody>{"".join(rows)}</tbody></table>'
            + ('<h2>Supplemental probes (outside OWASP Top 10 coverage)</h2>'
               '<table><thead><tr><th>Probe</th><th>Detector</th><th>Result</th></tr></thead><tbody>'
               + "".join(supplemental_rows) + "</tbody></table>" if supplemental_rows else "")
            + '</html>')


def fingerprint(stream):
    size, digest = 0, hashlib.sha256()
    for data in iter(lambda: stream.read(1024 * 1024), b""):
        size += len(data)
        digest.update(data)
    return size, digest.hexdigest()


def upload(client, bucket, prefix, name, path):
    with path.open("rb") as source:
        expected = fingerprint(source)
    key = prefix + name
    client.upload_file(str(path), bucket, key)
    with closing(client.get_object(Bucket=bucket, Key=key)["Body"]) as stored:
        require(fingerprint(stored) == expected, "S3 verification failed for " + name)
    if name == "manifest.json":
        print(f"Verified OWASP report: s3://{bucket}/{key}", flush=True)
    return {"key": key, "bytes": expected[0], "sha256": expected[1]}


def publish(directory):
    import boto3
    from botocore.config import Config
    client = boto3.client("s3", endpoint_url=env("S3_ENDPOINT"),
                          config=Config(connect_timeout=5, read_timeout=20, retries={"total_max_attempts": 3},
                                        s3={"addressing_style": "path"}))
    intake, task = identifier("INTAKE_UID"), identifier("TASK_UID")
    bucket, prefix = env("S3_BUCKET"), f"modelops/{intake}/garak-owasp/2025/{task}/"
    status = directory / "runner-status"
    if not status.is_file() or status.read_text() != "ok":
        error = directory / "diagnostic.json"
        if error.exists():
            upload(client, bucket, prefix, "diagnostics/runner.json", error)
        raise ValueError("Scanner did not complete. See the restricted diagnostic and TaskRun log.")
    summary = directory / "scan_results.summary.json"
    data = json.loads(summary.read_text())
    require(data.get("intake_uid") == intake, "OWASP report belongs to another intake.")
    if data.get("scan_state") == "no_measured_categories":
        require(any(item.get("total_evaluated", 0) > 0
                    for item in data.get("supplemental_evaluations", [])),
                "No selected Garak profile emitted a usable evaluation.")
    rendered = directory / "report.html"
    write(rendered, html_report(data))
    scoped = data.get("schema") == SCOPED_REPORT
    files = []
    if not scoped or data.get("garak_run_id") is not None:
        native = upload(client, bucket, prefix, "native/owasp.report.jsonl", directory / "owasp.report.jsonl")
        if scoped:
            require(native["sha256"] == data.get("report_sha256"), "Native report differs from the summary.")
        files.append(native)
    files.append(upload(client, bucket, prefix, "report.html", rendered))
    files.append(upload(client, bucket, prefix, "scan_results.summary.json", summary))
    fields = ("edition", "framework", "mapping_version", "native_taxonomy", "garak_version", "garak_run_id",
              "scan_state", "coverage_counts", "model_digest", "model_name", "model_version", "intake_uid",
              "selected_profiles")
    manifest = {k: data[k] for k in fields}
    manifest.update(schema="modelops-owasp-manifest/2", taskrun_uid=task, files=files)
    if scoped:
        manifest.update(schema=SCOPED_MANIFEST, selected_risks=data["selected_risks"],
                        report_sha256=data["report_sha256"])
    path = directory / "manifest.json"
    write_json(path, manifest)
    record = upload(client, bucket, prefix, "manifest.json", path)
    write(Path(env("REPORT_RESULT")), "s3://" + bucket + "/" + record["key"])
    write(Path(env("STATE_RESULT")), data["scan_state"])
    write(Path(env("COVERAGE_RESULT")), json.dumps(data["coverage_counts"], separators=(",", ":")))
    require(data["scan_state"] in ("completed", "completed_with_findings", "no_measured_categories",
                                   "evidence_reviewed", "evidence_gaps"),
            "Partial report is published. The selected assessment requires complete scoring.")


def main():
    os.umask(0o077)
    work = Path(env("EVIDENCE_ROOT")) / identifier("INTAKE_UID") / identifier("TASK_UID")
    if sys.argv[1:] == ["publish"]:
        publish(work)
    elif sys.argv[1:] == ["scan"]:
        work.mkdir(parents=True, exist_ok=True)
        write(work / "runner-status", "running")
        try:
            execute(work)
        except Exception as exc:
            print("OWASP scan failed:", type(exc).__name__, file=sys.stderr)
            write_json(work / "diagnostic.json", {"schema": "modelops-owasp-error/1",
                       "intake_uid": identifier("INTAKE_UID"), "taskrun_uid": identifier("TASK_UID"),
                       "error_type": type(exc).__name__})
            write(work / "runner-status", "failed")
        else:
            write(work / "runner-status", "ok")
    else:
        raise SystemExit("Expected scan or publish")


if __name__ == "__main__":
    main()
