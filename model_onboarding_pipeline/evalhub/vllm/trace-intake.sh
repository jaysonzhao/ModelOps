#!/usr/bin/env bash
# Show the recorded inputs and results for one root intake. Only reads Tekton objects.
set -eu
exec python3 - "$@" <<'PY'
import json
import re
import subprocess
import sys

name_pattern = r"[a-z0-9](?:[-a-z0-9]{0,61}[a-z0-9])?"
if len(sys.argv) != 2 or len(sys.argv[1]) > 253 or not all(
    re.fullmatch(name_pattern, part) for part in sys.argv[1].split(".")
):
    sys.exit("Usage: trace-intake.sh ROOT_PIPELINERUN_NAME")
name = sys.argv[1]
prepare, reporter, gate = "prepare-modelcar", "garak-benchmark-reports", "verify-garak-benchmark-result"

def get(*args):
    command = ["oc", "--request-timeout=15s", "-n", "vllm", "get", *args, "-o", "json"]
    try:
        output = subprocess.check_output(command, timeout=25)
        return json.loads(output)
    except (OSError, subprocess.SubprocessError, ValueError):
        sys.exit("Unable to read Tekton objects in vllm. Check the name, cluster connection and permissions.")

def condition(obj):
    conditions = obj.get("status", {}).get("conditions", [])
    succeeded = next((v for v in conditions if v.get("type") == "Succeeded"), {})
    status, reason = succeeded.get("status"), succeeded.get("reason", "")
    return (status if status in ("True", "False", "Unknown") else "unavailable",
            reason if re.fullmatch(r"[A-Za-z0-9_-]{1,128}", reason) else "pending")

root = get("pipelineruns.tekton.dev", name)
spec, status = root["spec"], root.get("status", {})
snapshot = status.get("pipelineSpec") or spec.get("pipelineSpec") or {}
defined = {t["name"] for t in snapshot.get("tasks", [])}
reference = spec.get("pipelineRef", {}).get("name")
if reference != "model-intake-pipeline" and not (reference is None and prepare in defined and reporter in defined):
    sys.exit("Pass the root model-intake-pipeline PipelineRun name.")
uid = root["metadata"]["uid"]
if not re.fullmatch(name_pattern, uid):
    sys.exit("The root PipelineRun UID is incompatible with the ModelOps reporter.")
outcome, reason = condition(root)
print(f"Root vllm/{name}  Succeeded={outcome} ({reason})\nRoot intake UID: {uid}")

params = {p["name"]: p.get("default") for p in snapshot.get("params", [])}
params.update({p["name"]: p["value"] for p in spec.get("params", [])})
enabled = params.get("run-garak-benchmarks")
shown = enabled if enabled in ("true", "false") else "unavailable or invalid"
print(f"run-garak-benchmarks: {shown}")
current, legacy = (params.get(key, "") for key in ("garak-benchmark-id", "garak-benchmark-ids"))
ids = ("owasp_llm_top10", "avid", "avid_security", "avid_ethics", "avid_performance",
       "intents", "quality", "cwe", "quick")
selected = None
if isinstance(current, str) and isinstance(legacy, str):
    current, legacy = current.strip(), legacy.strip()
    if (not current or not legacy or current == legacy) and (current or legacy) in ids:
        selected = current or legacy
if selected:
    print(f"Benchmark ID: {selected}" + (" (legacy singleton)" if not current else ""))
    print(f"EvalHub lookup tag: modelops-{uid}-{selected}")
elif current or legacy:
    print("Benchmark ID: invalid or conflicting selection. The reporter requires one catalog ID.")
else:
    print("Benchmark ID: none recorded.")

selector = f"tekton.dev/pipelineRun={name},tekton.dev/pipelineTask in ({prepare},{reporter},{gate})"
tasks = get("taskruns.tekton.dev", "-l", selector)["items"]
skipped = {item["name"] for item in status.get("skippedTasks", [])}
for step in (prepare, reporter, gate):
    matches = [t for t in tasks if t["metadata"].get("labels", {}).get("tekton.dev/pipelineTask") == step
               and any(ref.get("uid") == uid and ref.get("kind") == "PipelineRun"
                       for ref in t["metadata"].get("ownerReferences", []))]
    if not matches:
        if step in skipped:
            state = "skipped by Tekton"
        elif defined and step not in defined:
            state = "absent from this run's pipeline definition"
        elif outcome in ("True", "False"):
            state = "no retained TaskRun (root already finished)"
        else:
            state = "no TaskRun yet"
        print(f"{step}: {state}")
        continue
    for task in sorted(matches, key=lambda t: (t["metadata"].get("creationTimestamp", ""), t["metadata"]["name"])):
        metadata, tr_status = task["metadata"], task.get("status", {})
        succeeded, tr_reason = condition(task)
        print(f"{step}: {metadata['name']}  Succeeded={succeeded} ({tr_reason})")
        results = {r["name"]: r["value"] for r in tr_status.get("results", tr_status.get("taskResults", []))}
        if step == prepare:
            digest = results.get("internal-modelcar-digest")
            print("  Model digest:", digest if isinstance(digest, str) and re.fullmatch(r"sha256:[0-9a-f]{64}", digest)
                  else "no valid full digest recorded")
        if step == reporter:
            state = results.get("scan-state")
            print("  scan-state:", state if state in ("complete", "evidence_gaps", "evaluation_error", "benchmark_failed") else "unavailable")
            uri = results.get("report-uri")
            path = f"/modelops/{uid}/garak-benchmarks/{metadata['uid']}/manifest.json"
            valid = isinstance(uri, str) and re.fullmatch(r"s3://[a-z0-9][a-z0-9.-]*" + re.escape(path), uri)
            print("  S3 manifest URI from TaskRun:", uri if valid else "no valid URI recorded")
PY
