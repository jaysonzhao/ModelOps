#!/usr/bin/env python3
"""Idempotently dispatch verified successful intake runs to promotion."""

import base64
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import ssl
import time
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen


NAMESPACE = os.environ.get("PIPELINE_NAMESPACE", "vllm")
ROOT_PIPELINE = os.environ.get("ROOT_PIPELINE_NAME", "model-intake-pipeline")
PROMOTION_PIPELINE = os.environ.get("PROMOTION_PIPELINE_NAME", "model-intake-promotion")
SERVICE_ACCOUNT = os.environ.get("PIPELINE_SERVICE_ACCOUNT", "pipeline")
API = "https://kubernetes.default.svc"
SA_DIR = Path("/var/run/secrets/kubernetes.io/serviceaccount")
TOKEN = (SA_DIR / "token").read_text(encoding="utf-8").strip()
TLS = ssl.create_default_context(cafile=str(SA_DIR / "ca.crt"))


class DispatchError(Exception):
    pass


def request(method, path, body=None, content_type="application/json"):
    data = None if body is None else json.dumps(body, separators=(",", ":")).encode()
    req = Request(API + path, data=data, method=method, headers={
        "Authorization": "Bearer " + TOKEN,
        "Accept": "application/json",
        "Content-Type": content_type,
    })
    try:
        with urlopen(req, context=TLS, timeout=20) as response:
            raw = response.read()
            return response.status, json.loads(raw) if raw else {}
    except HTTPError as exc:
        raw = exc.read()
        try:
            value = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            value = {}
        return exc.code, value
    except (URLError, TimeoutError) as exc:
        raise DispatchError("Kubernetes API request failed: " + type(exc).__name__) from exc


def get_json(path):
    code, value = request("GET", path)
    if code != 200:
        raise DispatchError("Kubernetes API read failed with HTTP {}".format(code))
    return value


def list_all_runs():
    query = urlencode({"limit": "100"})
    path = "/apis/tekton.dev/v1/namespaces/{}/pipelineruns?{}".format(quote(NAMESPACE), query)
    while path:
        page = get_json(path)
        for run in page.get("items", []):
            yield run
        token = (page.get("metadata") or {}).get("continue")
        path = ("/apis/tekton.dev/v1/namespaces/{}/pipelineruns?{}".format(
            quote(NAMESPACE), urlencode({"limit": "100", "continue": token})) if token else "")


def result_map(run):
    return {x.get("name"): x.get("value") for x in (run.get("status", {}).get("results") or [])
            if isinstance(x, dict)}


def condition_succeeded(run):
    return any(c.get("type") == "Succeeded" and c.get("status") == "True"
               for c in (run.get("status", {}).get("conditions") or []))


def param_map(run):
    return {x.get("name"): x.get("value") for x in run.get("spec", {}).get("params", [])
            if isinstance(x, dict) and x.get("name")}


def parse_duration(value):
    if not isinstance(value, str):
        return 6 * 3600
    units = {"h": 3600, "m": 60, "s": 1}
    matches = list(re.finditer(r"([0-9]+)(h|m|s)", value))
    if not matches or "".join(m.group(0) for m in matches) != value:
        raise DispatchError("Pipeline timeout has an unsupported format")
    return sum(int(m.group(1)) * units[m.group(2)] for m in matches)


def parse_time(value):
    if not value:
        return datetime.now(timezone.utc)
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def workspace_contract(parent, payload):
    actual = None
    for item in parent.get("spec", {}).get("workspaces", []):
        if item.get("name") == "shared-workspace":
            actual = item.get("persistentVolumeClaim", {}).get("claimName")
            break
    workspace = payload.get("workspace") or {}
    if not actual or workspace.get("claimName") != actual:
        raise DispatchError("Handoff PVC does not match the source PipelineRun workspace")
    expected_subpath = "requests/" + parent["metadata"]["uid"]
    if workspace.get("subPath") != expected_subpath:
        raise DispatchError("Handoff workspace subPath does not match the intake UID")
    return {"name": "shared-workspace", "persistentVolumeClaim": {
        "claimName": actual, "subPath": expected_subpath}}


def verify_image_contract(parent, results, payload):
    digest = results.get("published-modelcar-digest", "")
    ref = results.get("published-modelcar-ref", "")
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
        raise DispatchError("PipelineRun published-modelcar-digest is missing or malformed")
    if not re.fullmatch(r"[a-z0-9.-]+(?::[0-9]+)?(?:/[a-z0-9._-]+)+@sha256:[0-9a-f]{64}", ref):
        raise DispatchError("PipelineRun published-modelcar-ref is not digest-qualified")
    if ref.rsplit("@", 1)[1] != digest:
        raise DispatchError("Published image reference and digest result disagree")
    if payload.get("published_ref") != ref or payload.get("published_digest") != digest:
        raise DispatchError("Handoff image identity does not match the PipelineRun results")
    params = payload.get("params") or {}
    if params.get("modelcar-image") != ref:
        raise DispatchError("Promotion input is not the verified published ModelCar digest")
    publishing = get_json("/api/v1/namespaces/{}/configmaps/modelcar-publishing".format(quote(NAMESPACE)))
    base = ((publishing.get("data") or {}).get("repository") or "").strip().strip("/")
    if not base or ref.rsplit("@", 1)[0] != base + "/" + payload.get("model_name", ""):
        raise DispatchError("Published reference is outside the configured ModelCar repository/model path")


def read_handoff(parent, results):
    handoff_name = results.get("handoff-name", "")
    handoff_hash = results.get("handoff-sha256", "")
    if not handoff_name or not re.fullmatch(r"[a-z0-9-]{1,63}", handoff_name):
        raise DispatchError("PipelineRun handoff-name is missing or invalid")
    if not re.fullmatch(r"[0-9a-f]{64}", handoff_hash):
        raise DispatchError("PipelineRun handoff-sha256 is missing or invalid")
    obj = get_json("/api/v1/namespaces/{}/configmaps/{}".format(quote(NAMESPACE), quote(handoff_name)))
    meta = obj.get("metadata", {})
    if meta.get("labels", {}).get("modelops.example.io/intake-uid") != parent["metadata"]["uid"]:
        raise DispatchError("Handoff ConfigMap belongs to another intake")
    if meta.get("annotations", {}).get("modelops.example.io/handoff-sha256") != handoff_hash:
        raise DispatchError("Handoff ConfigMap SHA-256 annotation does not match the PipelineRun result")
    raw = (obj.get("data") or {}).get("payload.json")
    if not isinstance(raw, str) or hashlib.sha256(raw.encode()).hexdigest() != handoff_hash:
        raise DispatchError("Handoff payload bytes failed SHA-256 verification")
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise DispatchError("Handoff payload is invalid JSON") from exc
    if payload.get("schema") != "modelops-promotion-handoff/1":
        raise DispatchError("Handoff schema is unsupported")
    if payload.get("logical_intake_uid") != parent["metadata"]["uid"]:
        raise DispatchError("Handoff logical intake UID does not match the parent run")
    if payload.get("publishing_run_uid") != parent["metadata"]["uid"]:
        raise DispatchError("Handoff publishing run UID does not match the parent run")
    verify_image_contract(parent, results, payload)
    return handoff_name, handoff_hash, payload


def promotion_params(payload):
    params = payload.get("params")
    if not isinstance(params, dict) or not params:
        raise DispatchError("Handoff does not contain promotion parameters")
    forbidden = {"evalhub-token", "huggingface-token", "s3-access-key-id", "s3-secret-access-key",
                 "scan-s3-access-key-id", "scan-s3-secret-access-key"}
    if forbidden.intersection(params):
        raise DispatchError("Handoff contains legacy secret-valued parameters")
    if params.get("values-content"):
        raise DispatchError("Sensitive Helm values must be referenced through values-content-secret-name")
    return [{"name": k, "value": v} for k, v in sorted(params.items())]


def child_manifest(parent, handoff_name, handoff_hash, payload, workspace):
    uid = parent["metadata"]["uid"]
    child_name = "promote-" + uid
    started = parse_time(parent.get("status", {}).get("startTime") or parent["metadata"].get("creationTimestamp"))
    root_timeout = parse_duration(parent.get("spec", {}).get("timeouts", {}).get("pipeline", "6h0m0s"))
    max_promotion = int(payload.get("promotion_timeout_seconds", 8 * 3600))
    if max_promotion <= 0 or max_promotion > 24 * 3600:
        raise DispatchError("Promotion timeout in handoff is outside the supported range")
    deadline = started.timestamp() + root_timeout + max_promotion
    remaining = int(deadline - datetime.now(timezone.utc).timestamp())
    child_timeout = min(max_promotion, remaining)
    if child_timeout <= 0:
        raise DispatchError("The combined sandbox/promotion deadline has expired")
    metadata = parent["metadata"]
    source_run = metadata["name"]
    model_name = payload["model_name"]
    child = {
        "apiVersion": "tekton.dev/v1",
        "kind": "PipelineRun",
        "metadata": {
            "name": child_name,
            "namespace": NAMESPACE,
            "labels": {
                "modelops.example.io/phase": "promotion",
                "modelops.example.io/intake-uid": uid,
                "app.kubernetes.io/managed-by": "modelops-promotion-dispatcher",
            },
            "annotations": {
                "modelops.example.io/source-run-name": source_run,
                "modelops.example.io/publishing-run-uid": metadata["uid"],
                "modelops.example.io/handoff-sha256": handoff_hash,
                "modelops.example.io/handoff-name": handoff_name,
                "modelops.example.io/model-name": model_name,
            },
        },
        "spec": {
            "pipelineRef": {"name": PROMOTION_PIPELINE},
            "params": promotion_params(payload),
            "taskRunTemplate": {"serviceAccountName": SERVICE_ACCOUNT},
            "timeouts": {"pipeline": "{}h{}m{}s".format(child_timeout // 3600,
                                                            (child_timeout % 3600) // 60,
                                                            child_timeout % 60)},
            "workspaces": [workspace],
        },
    }
    return child


def verify_existing(existing, expected):
    em, xm = existing.get("metadata", {}), expected.get("metadata", {})
    es, xs = existing.get("spec", {}), expected.get("spec", {})
    for label in ("modelops.example.io/phase", "modelops.example.io/intake-uid"):
        if (em.get("labels") or {}).get(label) != (xm.get("labels") or {}).get(label):
            raise DispatchError("A PipelineRun with the deterministic promotion name has a mismatched label")
    for annotation in ("modelops.example.io/source-run-name", "modelops.example.io/publishing-run-uid",
                       "modelops.example.io/handoff-sha256", "modelops.example.io/handoff-name"):
        if (em.get("annotations") or {}).get(annotation) != (xm.get("annotations") or {}).get(annotation):
            raise DispatchError("Existing promotion PipelineRun does not match this verified handoff")
    if es.get("pipelineRef", {}).get("name") != PROMOTION_PIPELINE:
        raise DispatchError("Existing child points to a different Pipeline")
    if es.get("params") != xs.get("params"):
        raise DispatchError("Existing child promotion parameters differ from the verified handoff")
    if es.get("taskRunTemplate", {}).get("serviceAccountName") != SERVICE_ACCOUNT:
        raise DispatchError("Existing child uses an unexpected TaskRun service account")


def patch_parent(parent, annotations):
    name = quote(parent["metadata"]["name"])
    path = "/apis/tekton.dev/v1/namespaces/{}/pipelineruns/{}".format(quote(NAMESPACE), name)
    for _ in range(4):
        current = get_json(path)
        metadata = current.get("metadata", {})
        merged = dict(metadata.get("annotations") or {})
        merged.update(annotations)
        body = {"metadata": {"resourceVersion": metadata.get("resourceVersion"), "annotations": merged}}
        code, result = request("PATCH", path, body, "application/merge-patch+json")
        if code == 200:
            return result
        if code != 409:
            raise DispatchError("Could not record promotion dispatch on parent (HTTP {})".format(code))
    raise DispatchError("Promotion dispatch annotation conflicted repeatedly")


def record_error(parent, exc):
    message = re.sub(r"[\r\n]+", " ", str(exc))[:240]
    try:
        patch_parent(parent, {"modelops.example.io/dispatch-state": "error",
                              "modelops.example.io/dispatch-error": message})
    except Exception as patch_exc:
        print("Could not record handoff error on {}: {}".format(
            parent.get("metadata", {}).get("name"), type(patch_exc).__name__))
    print("Promotion dispatch rejected for {}: {}".format(parent.get("metadata", {}).get("name"), message))


def dispatch(parent):
    meta = parent.get("metadata", {})
    name = meta.get("name", "")
    annotations = meta.get("annotations") or {}
    if annotations.get("modelops.example.io/promotion-run-uid"):
        return
    if parent.get("spec", {}).get("pipelineRef", {}).get("name") != ROOT_PIPELINE:
        return
    if not condition_succeeded(parent):
        return
    results = result_map(parent)
    contract_results = {"published-modelcar-ref", "published-modelcar-digest", "handoff-name", "handoff-sha256"}
    # Ignore successful historical runs with no split-workflow result contract.
    if not contract_results.intersection(results):
        return
    try:
        missing = sorted(k for k in contract_results if not results.get(k))
        if missing:
            raise DispatchError("Successful intake is missing promotion results: " + ", ".join(missing))
        handoff_name, handoff_hash, payload = read_handoff(parent, results)
        workspace = workspace_contract(parent, payload)
        promotion_pipeline = get_json("/apis/tekton.dev/v1/namespaces/{}/pipelines/{}".format(
            quote(NAMESPACE), quote(PROMOTION_PIPELINE)))
        declared = {p.get("name") for p in promotion_pipeline.get("spec", {}).get("params", [])}
        supplied = set(payload.get("params", {}))
        if declared != supplied:
            raise DispatchError("Handoff parameter set does not match model-intake-promotion declaration")
        expected = child_manifest(parent, handoff_name, handoff_hash, payload, workspace)
        child_path = "/apis/tekton.dev/v1/namespaces/{}/pipelineruns/{}".format(
            quote(NAMESPACE), quote(expected["metadata"]["name"]))
        code, child = request("POST", "/apis/tekton.dev/v1/namespaces/{}/pipelineruns".format(quote(NAMESPACE)), expected)
        if code == 201:
            print("Created promotion PipelineRun {} for {}.".format(child["metadata"]["name"], name))
        elif code == 409:
            child = get_json(child_path)
            verify_existing(child, expected)
            print("Found matching promotion PipelineRun {}; acknowledging dispatch.".format(child["metadata"]["name"]))
        else:
            raise DispatchError("Could not create promotion PipelineRun (HTTP {})".format(code))
        patch_parent(parent, {
            "modelops.example.io/dispatch-state": "dispatched",
            "modelops.example.io/promotion-run-name": child["metadata"]["name"],
            "modelops.example.io/promotion-run-uid": child["metadata"]["uid"],
            "modelops.example.io/dispatch-contract-sha256": handoff_hash,
        })
    except DispatchError as exc:
        record_error(parent, exc)
    except Exception as exc:
        record_error(parent, DispatchError("unexpected controller error: " + type(exc).__name__))


def main():
    for run in list_all_runs():
        dispatch(run)


if __name__ == "__main__":
    main()
