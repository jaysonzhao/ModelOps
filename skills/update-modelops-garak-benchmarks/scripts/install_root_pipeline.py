#!/usr/bin/env python3
"""Install the benchmark reporting changes into an existing ModelOps root Pipeline."""
import argparse
import json
from pathlib import Path
import subprocess
import sys

NEW = "garak-benchmark-reports"
OLD = "garak-owasp-scan"
ROOT = "model-intake-pipeline"


def named(items, name):
    matches = [(index, item) for index, item in enumerate(items) if item["name"] == name]
    if len(matches) != 1:
        raise ValueError(f"Expected exactly one {name} entry, found {len(matches)}.")
    return matches[0]


def changes(live, desired):
    spec = live["spec"]
    tasks = spec["tasks"]
    before = spec["params"]
    additions = []
    for key in ("run-garak-benchmarks", "garak-benchmark-ids"):
        _, expected = named(desired["spec"]["params"], key)
        current = [p for p in before if p["name"] == key]
        if current:
            if len(current) != 1 or any(current[0].get(f) != expected[f] for f in ("type", "default")):
                raise ValueError("Unexpected type or default for " + key)
        else:
            additions.append({"op": "add", "path": "/spec/params/-", "value": expected})
    scan_index, scanner = named(tasks, OLD)
    teardown_index, teardown = named(tasks, "teardown-model")
    named(tasks, "openshift-qa-eval")
    named(tasks, "prepare-modelcar")
    _, source_scan = named(desired["spec"]["tasks"], OLD)
    guard = next(g for g in source_scan["when"] if g["input"] == "$(params.run-garak-benchmarks)")
    if scanner.get("taskRef", {}).get("name") != OLD or not any(
        g == {"input": "$(params.run-garak-owasp)", "operator": "in", "values": ["true"]} for g in scanner.get("when", [])
    ):
        raise ValueError("Existing OWASP gate differs from the supported baseline.")
    existing_guard = [g for g in scanner["when"] if g["input"] == guard["input"]]
    if existing_guard and existing_guard != [guard]:
        raise ValueError("Existing benchmark precedence differs from the source.")
    if not existing_guard:
        additions.append({"op": "add", "path": f"/spec/tasks/{scan_index}/when/-", "value": guard})
    _, new_node = named(desired["spec"]["tasks"], NEW)
    if any(t["name"] == NEW for t in tasks):
        _, installed = named(tasks, NEW)
        if any(installed.get(k) != new_node.get(k) for k in ("taskRef", "params", "when", "runAfter")):
            raise ValueError("Installed benchmark task wiring differs. Review the live Pipeline.")
    else:
        additions.append({"op": "add", "path": "/spec/tasks/-", "value": new_node})
    if OLD not in teardown.get("runAfter", []):
        raise ValueError("Expected the existing teardown dependency on the OWASP Task.")
    if NEW not in teardown["runAfter"]:
        additions.append({"op": "add", "path": f"/spec/tasks/{teardown_index}/runAfter/-", "value": NEW})
    if additions:
        additions.insert(0, {"op": "test", "path": "/metadata/resourceVersion", "value": live["metadata"]["resourceVersion"]})
    return additions


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("namespace")
    parser.add_argument("checkout", type=Path)
    parser.add_argument("--apply", action="store_true", help="Persist after the server dry run succeeds.")
    args = parser.parse_args()
    current = args.checkout / "model_onboarding_pipeline/garak-benchmarks/upgrade-benchmark-pipeline.py"
    if current.is_file():
        cmd = [sys.executable, str(current), args.namespace]
        subprocess.run(cmd + (["--apply"] if args.apply else []), check=True)
        return
    oc = ["oc", "-n", args.namespace]
    source = args.checkout / "model_onboarding_pipeline/model-intake-pipeline/pipeline/model-intake-pipeline.yaml"
    desired = json.loads(subprocess.check_output([*oc, "create", "--dry-run=client", "-f", str(source), "-o", "json"]))
    live = json.loads(subprocess.check_output([*oc, "get", "pipeline.tekton.dev", ROOT, "-o", "json"]))
    patch = changes(live, desired)
    if not patch:
        print("Benchmark pipeline wiring is installed.")
        return
    subprocess.run([*oc, "get", "task.tekton.dev", NEW, "-o", "name"], check=True)
    cmd = [*oc, "patch", "pipeline.tekton.dev", ROOT, "--type=json", "-p", json.dumps(patch)]
    subprocess.run([*cmd, "--dry-run=server"], check=True)
    if args.apply:
        subprocess.run(cmd, check=True)
    else:
        print("Server dry run succeeded. Pass --apply to persist the update.")


if __name__ == "__main__":
    main()
