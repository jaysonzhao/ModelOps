#!/usr/bin/env python3
"""Upgrade an existing ModelOps Pipeline to accept a single benchmark and gate its published result."""
import argparse
import json
from pathlib import Path
import runpy
import subprocess
import sys

ROOT = "model-intake-pipeline"
REPORTER = "garak-benchmark-reports"
SUBMITTER = "submit-garak-benchmark"
GATE = "verify-garak-benchmark-result"
HANDOFF = "create-promotion-handoff"
SELECTION = "garak-benchmark-id"
FAIL_ON_CRITERIA = "garak-fail-on-criteria"
CHECKOUT = Path(__file__).resolve().parents[2]
DEFINITION = CHECKOUT / "model_onboarding_pipeline/model-intake-pipeline/pipeline/model-intake-pipeline.yaml"


def indexed(items):
    result = {}
    for i, item in enumerate(items):
        name = item["name"]
        if name in result:
            raise ValueError(f"Duplicate entry {name}.")
        result[name] = (i, item)
    return result


def require(condition, message):
    if not condition:
        raise ValueError(message)


def check_gate_conditions(live, target):
    ref = live.get("taskRef", {})
    require(ref.get("name") == target["taskRef"]["name"] and ref.get("kind", "Task") == "Task"
            and not ref.get("resolver"), f"Unexpected Task reference for {live['name']}.")
    require(live.get("when") == target.get("when")
            and live.get("onError", "stopAndFail") == target.get("onError", "stopAndFail"),
            f"Unexpected activation or failure handling for {live['name']}.")
    require(set(target["runAfter"]) <= set(live.get("runAfter", [])), f"Unexpected ordering for {live['name']}.")


def add_dependency(ops, index, task, dependency):
    dependencies = task.get("runAfter", [])
    if dependency in dependencies:
        return
    if "runAfter" in task:
        ops.append({"op": "add", "path": f"/spec/tasks/{index}/runAfter/-", "value": dependency})
    else:
        ops.append({"op": "add", "path": f"/spec/tasks/{index}/runAfter", "value": [dependency]})


def check_task_activation(live, target):
    ref = live.get("taskRef", {})
    require(ref.get("name") == target["taskRef"]["name"] and ref.get("kind", "Task") == "Task"
            and not ref.get("resolver"), f"Unexpected Task reference for {live['name']}.")
    require(live.get("when") == target.get("when")
            and live.get("onError", "stopAndFail") == target.get("onError", "stopAndFail"),
            f"Unexpected activation or failure handling for {live['name']}.")


def check_task_identity(live, target):
    check_task_activation(live, target)
    current = {p["name"]: p.get("value") for p in live.get("params", [])}
    expected = {p["name"]: p.get("value") for p in target.get("params", [])}
    require(current == expected, f"Unexpected parameter wiring for {live['name']}.")


def changes(live, desired):
    tasks = indexed(live["spec"]["tasks"])
    target = indexed(desired["spec"]["tasks"])
    params = indexed(live["spec"]["params"])
    proposed_params = indexed(desired["spec"]["params"])
    ops = []
    if REPORTER not in tasks:
        # Use the existing pre-benchmark upgrade logic to introduce its optional Task and defaults.
        previous = CHECKOUT / "skills/update-modelops-garak-benchmarks/scripts/install_root_pipeline.py"
        ops.extend(runpy.run_path(str(previous))["changes"](live, desired)[1:])
    else:
        idx, task = tasks[REPORTER]
        new_task = target[REPORTER][1]
        check_task_activation(task, new_task)
        add_dependency(ops, idx, task, SUBMITTER)
        require(REPORTER in tasks["teardown-model"][1]["runAfter"], "Sandbox teardown must wait for the reporter.")
        for name in ("run-garak-benchmarks", "garak-benchmark-ids"):
            require(name in params and params[name][1].get("type") == "string", f"Missing declared string parameter {name}.")
        # Tekton may return the former 70m0s default in canonical Go duration form.
        previous_defaults = ("15m", "15m0s", "70m", "70m0s", "1h10m", "1h10m0s")
        if task.get("timeout") in previous_defaults and new_task.get("timeout") != task["timeout"]:
            ops.append({"op": "replace", "path": f"/spec/tasks/{idx}/timeout", "value": new_task["timeout"]})
        current = indexed(task["params"])
        for binding in new_task["params"]:
            key = binding["name"]
            if key in current:
                require(current[key][1]["value"] == binding["value"], f"Conflicting reporter binding for {key}.")
            else:
                require(key == "benchmark-id", f"Missing original reporter binding {key}.")
                ops.append({"op": "add", "path": f"/spec/tasks/{idx}/params/-", "value": binding})

    submitter_target = target[SUBMITTER][1]
    if SUBMITTER not in tasks:
        ops.append({"op": "add", "path": "/spec/tasks/-", "value": submitter_target})
    else:
        submitter_idx, submitter = tasks[SUBMITTER]
        check_task_identity(submitter, submitter_target)
        require(set(submitter_target.get("runAfter", [])) == {"openshift-qa-eval"},
                "Unexpected source dependency for the producer Task.")
        add_dependency(ops, submitter_idx, submitter, "openshift-qa-eval")
    for name in (SELECTION, FAIL_ON_CRITERIA):
        desired_param = proposed_params[name][1]
        if name not in params:
            ops.append({"op": "add", "path": "/spec/params/-", "value": desired_param})
        else:
            current_param = params[name][1]
            require(all(current_param.get(key) == desired_param[key] for key in ("type", "default")),
                    f"Conflicting {name} type or default.")

    require("teardown-model" in tasks["publish-modelcar"][1].get("runAfter", []),
            "Image publication must wait for teardown.")
    index, handoff = tasks[HANDOFF]
    require("publish-modelcar" in handoff.get("runAfter", []), "Promotion handoff must wait for image publication.")
    desired_gate = target[GATE][1]
    if GATE in tasks:
        gate_index, existing = tasks[GATE]
        check_gate_conditions(existing, desired_gate)
        current = indexed(existing.get("params", []))
        for binding in desired_gate["params"]:
            key = binding["name"]
            if key == FAIL_ON_CRITERIA and key not in current:
                ops.append({"op": "add", "path": f"/spec/tasks/{gate_index}/params/-", "value": binding})
                continue
            require(key in current and current[key][1]["value"] == binding["value"],
                    f"Conflicting gate binding for {key}.")
    else:
        ops.append({"op": "add", "path": "/spec/tasks/-", "value": desired_gate})
    if GATE not in handoff["runAfter"]:
        ops.append({"op": "add", "path": f"/spec/tasks/{index}/runAfter/-", "value": GATE})
    if ops:
        ops.insert(0, {"op": "test", "path": "/metadata/resourceVersion", "value": live["metadata"]["resourceVersion"]})
    return ops


def resource(oc, *args):
    return json.loads(subprocess.check_output([*oc, *args, "-o", "json"]))


def install(namespace, apply):
    oc = ["oc", "-n", namespace]
    desired = resource(oc, "create", "--dry-run=client", "-f", str(DEFINITION))
    live = resource(oc, "get", "pipeline.tekton.dev", ROOT)
    reporter = resource(oc, "get", "task.tekton.dev", REPORTER)["spec"]
    require({"benchmark-id", "benchmark-ids"} <= indexed(reporter.get("params", [])).keys()
            and "scan-state" in indexed(reporter.get("results", [])), "Install the updated reporting Task first.")
    gate = resource(oc, "get", "task.tekton.dev", GATE)["spec"]
    require({"scan-state", FAIL_ON_CRITERIA} <= indexed(gate.get("params", [])).keys(),
            "Install the updated benchmark gate Task first.")
    submitter = resource(oc, "get", "task.tekton.dev", SUBMITTER)
    require({"intake-uid", "model-digest", "benchmark-id", "benchmark-ids", "model-name",
             "target-namespace", "target"} <= indexed(submitter.get("spec", {}).get("params", [])).keys()
            and "evalhub-job-id" in indexed(submitter.get("spec", {}).get("results", [])),
            "Install the separate EvalHub producer Task first.")
    ops = changes(live, desired)
    if not ops:
        print("Single-benchmark pipeline wiring is already installed.")
        return
    cmd = [*oc, "patch", "pipeline.tekton.dev", ROOT, "--type=json", "-p", json.dumps(ops)]
    subprocess.run([*cmd, "--dry-run=server"], check=True)
    if apply:
        subprocess.run(cmd, check=True)
    else:
        print("Server dry run passed. Supply --apply to persist the patch.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("namespace", help="Namespace containing the ModelOps Pipeline.")
    parser.add_argument("--apply", action="store_true", help="Persist after the successful dry run.")
    args = parser.parse_args()
    try:
        install(args.namespace, args.apply)
    except (KeyError, ValueError, OSError, subprocess.CalledProcessError) as error:
        sys.exit(f"Pipeline upgrade stopped: {error}")
