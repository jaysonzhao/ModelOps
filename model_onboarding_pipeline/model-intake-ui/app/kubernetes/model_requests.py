import logging
import re
from urllib.parse import urlencode, urlsplit

from app.garak_profiles import GARAK_BENCHMARKS, normalize_benchmark_ids, normalize_profile_ids, profile_labels

from app.config import (
    MODELREQUEST_GROUP, MODELREQUEST_PLURAL, MODELREQUEST_VERSION, PIPELINE_NAMESPACE, S3_SECURITY_BUCKET,
)
from app.kubernetes.client import custom_api, core_api

logger = logging.getLogger(__name__)


def _list_custom(group, version, plural, namespace=None, limit=100, label_selector=None, cluster=False):
    kwargs = {}
    if label_selector:
        kwargs["label_selector"] = label_selector
    if limit:
        kwargs["limit"] = limit
    try:
        if cluster:
            resp = custom_api().list_cluster_custom_object(
                group=group, version=version, plural=plural, **kwargs
            )
        else:
            resp = custom_api().list_namespaced_custom_object(
                group=group,
                version=version,
                namespace=namespace or PIPELINE_NAMESPACE,
                plural=plural,
                **kwargs,
            )
        return resp.get("items", []) or []
    except Exception as exc:
        logger.warning("list %s/%s failed: %s", group, plural, exc)
        return []


def list_model_requests(namespace=None, limit=100, label_selector=None):
    items = _list_custom(
        MODELREQUEST_GROUP,
        MODELREQUEST_VERSION,
        MODELREQUEST_PLURAL,
        namespace=namespace,
        limit=limit,
        label_selector=label_selector,
    )
    items.sort(key=lambda x: x.get("metadata", {}).get("creationTimestamp", ""), reverse=True)
    return items


def get_model_request(name, namespace=None):
    ns = namespace or PIPELINE_NAMESPACE
    return custom_api().get_namespaced_custom_object(
        group=MODELREQUEST_GROUP,
        version=MODELREQUEST_VERSION,
        namespace=ns,
        plural=MODELREQUEST_PLURAL,
        name=name,
    )


def create_model_request(name, spec, namespace=None):
    ns = namespace or PIPELINE_NAMESPACE
    body = {
        "apiVersion": f"{MODELREQUEST_GROUP}/{MODELREQUEST_VERSION}",
        "kind": "ModelRequest",
        "metadata": {
            "name": name,
            "namespace": ns,
            "labels": {"app.kubernetes.io/created-by": "model-intake-ui"},
        },
        "spec": spec,
    }
    return custom_api().create_namespaced_custom_object(
        group=MODELREQUEST_GROUP,
        version=MODELREQUEST_VERSION,
        namespace=ns,
        plural=MODELREQUEST_PLURAL,
        body=body,
    )


def get_pipeline_run(name, namespace=None):
    ns = namespace or PIPELINE_NAMESPACE
    return custom_api().get_namespaced_custom_object(
        group="tekton.dev",
        version="v1",
        namespace=ns,
        plural="pipelineruns",
        name=name,
    )


def list_pipeline_runs(namespace=None, limit=50, label_selector=None):
    items = _list_custom(
        "tekton.dev",
        "v1",
        "pipelineruns",
        namespace=namespace,
        limit=limit,
        label_selector=label_selector,
    )
    items = [x for x in items if (x.get("metadata", {}).get("labels") or {}).get(
        "modelops.example.io/phase") != "promotion"]
    items.sort(key=lambda x: x.get("metadata", {}).get("creationTimestamp", ""), reverse=True)
    return items


def list_capacity_plans(namespace=None, limit=50, label_selector=None):
    return _list_custom(
        MODELREQUEST_GROUP,
        MODELREQUEST_VERSION,
        "capacityplans",
        namespace=namespace,
        limit=limit,
        label_selector=label_selector,
    )


def list_lifecycle_profiles(namespace=None, limit=50):
    return _list_custom(
        MODELREQUEST_GROUP,
        MODELREQUEST_VERSION,
        "modellifecycleprofiles",
        namespace=namespace,
        limit=limit,
    )


def get_lifecycle_profile(name, namespace=None):
    ns = namespace or PIPELINE_NAMESPACE
    return custom_api().get_namespaced_custom_object(
        group=MODELREQUEST_GROUP,
        version=MODELREQUEST_VERSION,
        namespace=ns,
        plural="modellifecycleprofiles",
        name=name,
    )


def list_platform_configs(namespace=None, limit=50):
    return _list_custom(
        MODELREQUEST_GROUP,
        MODELREQUEST_VERSION,
        "platformconfigs",
        namespace=namespace,
        limit=limit,
    )


def list_inference_services(limit=200):
    items = _list_custom(
        "serving.kserve.io",
        "v1beta1",
        "inferenceservices",
        limit=limit,
        cluster=True,
    )
    if items:
        return items
    # Fallback when cluster-scoped list is forbidden: check known serving namespaces.
    seen = {}
    for ns in (PIPELINE_NAMESPACE, "vllm-staging", "vllm", "demo"):
        for item in _list_custom(
            "serving.kserve.io",
            "v1beta1",
            "inferenceservices",
            namespace=ns,
            limit=limit,
        ):
            key = "{}/{}".format(item.get("metadata", {}).get("namespace"), item.get("metadata", {}).get("name"))
            seen[key] = item
    return list(seen.values())


def inference_service_ready(item):
    for cond in item.get("status", {}).get("conditions", []) or []:
        if cond.get("type") == "Ready":
            return cond.get("status") == "True"
    return False


def _pipelinerun_params(pr):
    params = {}
    for item in pr.get("spec", {}).get("params", []) or []:
        name = item.get("name")
        if name:
            params[name] = item.get("value", "")
    return params


def _pipelinerun_phase(pr):
    for cond in pr.get("status", {}).get("conditions", []) or []:
        if cond.get("type") == "Succeeded":
            status = cond.get("status")
            if status == "True":
                return "Succeeded"
            if status == "False":
                return cond.get("reason") or "Failed"
            return cond.get("reason") or "Running"
    return "Pending"


def owasp_status(pr):
    params = _pipelinerun_params(pr)
    if params.get("run-garak-owasp") != "true":
        return {"label": "Off"}
    raw_profiles = params.get("garak-owasp-profiles", "factual")
    selected_profiles, unknown_profiles = normalize_profile_ids(raw_profiles)
    selected_labels = profile_labels(selected_profiles)
    if unknown_profiles:
        selected_labels = ["Unsupported profile selection"]
    elif not selected_labels:
        selected_labels = ["No profile selected"]
    states = {}
    if selected_profiles and all(p.startswith("LLM") for p in selected_profiles):
        states = {"evidence_reviewed": "Control evidence reviewed", "evidence_gaps": "Evidence missing for selected risks",
                  "completed_with_findings": "Findings reported", "partially_scored": "Partially scored"}
    return _task_report_status(pr, "garak-owasp-scan", "garak-owasp/2025", selected_labels, states)


def garak_request_status(pr):
    """Select the status panel for this root PipelineRun, including historical runs."""
    params = _pipelinerun_params(pr)
    resolved = pr.get("status", {}).get("pipelineSpec") or pr.get("spec", {}).get("pipelineSpec") or {}
    defined_params = {p.get("name") for p in resolved.get("params", [])}
    if params.get("run-garak-benchmarks") != "true":
        if params.get("run-garak-owasp") == "true" or (
                "run-garak-benchmarks" not in params and "run-garak-benchmarks" not in defined_params):
            return {"owasp2025": owasp_status(pr)}
        return {"garakBenchmarks": {"label": "Off"}}

    # Older runs may contain a list of benchmark IDs and their combined report.
    current = params.get("garak-benchmark-id", "")
    legacy = params.get("garak-benchmark-ids", "")
    selected, unknown = normalize_benchmark_ids(current or legacy)
    if current and (not isinstance(current, str) or current not in GARAK_BENCHMARKS or (legacy and current != legacy)):
        unknown.append("invalid single benchmark")
    labels = [f"{GARAK_BENCHMARKS[key]} ({key})" if current else GARAK_BENCHMARKS[key] for key in selected]
    if unknown or not selected:
        return {"garakBenchmarks": {"label": "Invalid benchmark selection", "profiles": labels}}
    states = {"complete": "Evaluation result available", "evidence_gaps": "Provider reports missing",
              "evaluation_error": "Evaluation result unavailable due to an error",
              "benchmark_failed": "EvalHub returned a failed verdict"}
    result = _task_report_status(pr, "garak-benchmark-reports", "garak-benchmarks", labels, states,
                                 expected_bucket=S3_SECURITY_BUCKET)
    return {"garakBenchmarks": result}


def _task_report_status(pr, task_name, directory, selected_labels, states, expected_bucket=None):
    profile_info = {"profiles": selected_labels}
    meta = pr["metadata"]
    ns, uid = meta["namespace"], meta["uid"]
    selector = "tekton.dev/pipelineRun={},tekton.dev/pipelineTask={}".format(meta["name"], task_name)
    try:
        found = custom_api().list_namespaced_custom_object("tekton.dev", "v1", ns, "taskruns",
                                                          label_selector=selector)
    except Exception as exc:
        logger.warning("could not read %s TaskRun status: %s", task_name, exc)
        return {"label": "Status unavailable", **profile_info}
    owned = [r for r in found.get("items", []) if any(ref.get("uid") == uid
             for ref in r.get("metadata", {}).get("ownerReferences", []))]
    if not owned:
        terminal = any(c.get("type") == "Succeeded" and c.get("status") in ("True", "False")
                       for c in pr.get("status", {}).get("conditions", []))
        return {"label": "Did not run" if terminal else "Pending", **profile_info}
    task = max(owned, key=lambda r: r["metadata"].get("creationTimestamp", ""))
    status = task.get("status", {})
    condition = next((c for c in status.get("conditions", []) if c.get("type") == "Succeeded"), {})
    labels = {"True": "Completed", "False": "Failed", "Unknown": "Running"}
    result = {"label": labels.get(condition.get("status"), "Pending"), **profile_info}
    fields = {r["name"]: r.get("value") for r in status.get("results", []) if "name" in r}
    uri = fields.get("report-uri")
    if not isinstance(uri, str):
        return result
    task_uid = task["metadata"].get("uid")
    if not uid or not task_uid:
        return result
    key = f"modelops/{uid}/{directory}/{task_uid}/manifest.json"
    try:
        target = urlsplit(uri)
    except ValueError:
        return result
    if (not re.fullmatch(r"[a-z0-9][a-z0-9.-]+[a-z0-9]", target.netloc)
            or uri != f"s3://{target.netloc}/{key}"):
        return result
    if expected_bucket is not None and (target.netloc != expected_bucket or condition.get("status") != "True"):
        return result
    if states:
        result["assessment"] = states.get(fields.get("scan-state"), "")
    result["uri"] = uri
    try:
        route = custom_api().get_namespaced_custom_object("route.openshift.io", "v1", ns, "routes", "benchmark-viewer")
        host = route["spec"]["host"]
        if re.fullmatch(r"[a-zA-Z0-9.-]+", host):
            result["url"] = "https://" + host + "/?" + urlencode({"file": key, "bucket": target.netloc})
    except Exception as exc:
        logger.warning("could not read results viewer Route: %s", exc)
    return result


def pipelinerun_as_request(pr):
    """Present a Tekton PipelineRun as a ModelRequest-shaped dict for the UI."""
    meta = pr.get("metadata", {})
    labels = meta.get("labels") or {}
    params = _pipelinerun_params(pr)
    phase = _pipelinerun_phase(pr)
    ready = phase == "Succeeded"
    model_uri = params.get("source-uri") or params.get("model-id") or params.get("model-name") or meta.get("name", "")
    asset_type_id = labels.get("modelops.example.io/asset-type", "llm-model")
    from app.assets import get_asset
    asset_def = get_asset(asset_type_id) or {}
    return {
        "assetType": asset_type_id,
        "assetTypeLabel": asset_def.get("label", "LLM Model"),
        "metadata": {
            "name": meta.get("name", ""),
            "namespace": meta.get("namespace", PIPELINE_NAMESPACE),
            "creationTimestamp": meta.get("creationTimestamp", ""),
        },
        "spec": {
            "model": {
                "sourceType": params.get("model-source", "huggingface"),
                "uri": model_uri,
                "name": params.get("model-name") or model_uri,
            },
            "requestedBy": params.get("requested-by") or "pipeline",
            "lifecycleProfile": "standard-generative-onboarding",
        },
        "status": {
            "phase": phase,
            "conditions": [
                {
                    "type": "Ready",
                    "status": "True" if ready else "False",
                    "reason": phase,
                    "message": "PipelineRun {}".format(phase),
                    "lastTransitionTime": pr.get("status", {}).get("completionTime")
                    or meta.get("creationTimestamp", ""),
                }
            ],
        },
        "kind": "PipelineRun",
    }


def promotion_status(pr):
    """Return the grouped second-stage status recorded on the sandbox PipelineRun."""
    annotations = (pr.get("metadata", {}).get("annotations") or {})
    state = annotations.get("modelops.example.io/dispatch-state")
    child_name = annotations.get("modelops.example.io/promotion-run-name")
    if state == "error":
        return {"label": "Dispatch failed", "message": annotations.get(
            "modelops.example.io/dispatch-error", "Promotion handoff was rejected.")}
    if not child_name:
        phase = _pipelinerun_phase(pr)
        if phase == "Succeeded":
            return {"label": "Waiting for dispatch"}
        return {"label": "Not started"}
    try:
        child = get_pipeline_run(child_name, namespace=pr.get("metadata", {}).get("namespace"))
        return {"label": _pipelinerun_phase(child), "name": child_name}
    except Exception as exc:
        logger.warning("could not read promotion PipelineRun %s: %s", child_name, exc)
        return {"label": "Status unavailable", "name": child_name}


def get_capacity_plan(name, namespace=None):
    ns = namespace or PIPELINE_NAMESPACE
    return custom_api().get_namespaced_custom_object(
        group=MODELREQUEST_GROUP,
        version=MODELREQUEST_VERSION,
        namespace=ns,
        plural="capacityplans",
        name=name,
    )


def resolve_evalhub_host():
    """Live EvalHub route host (no scheme). Empty if the route is missing."""
    from app.config import EVALHUB_NAMESPACE, EVALHUB_ROUTE_NAME

    try:
        route = custom_api().get_namespaced_custom_object(
            group="route.openshift.io",
            version="v1",
            namespace=EVALHUB_NAMESPACE,
            plural="routes",
            name=EVALHUB_ROUTE_NAME,
        )
        return (route.get("spec") or {}).get("host") or ""
    except Exception as exc:
        logger.warning("could not resolve EvalHub route: %s", exc)
        return ""


def create_pipeline_run(name, params, namespace=None):
    """Create a Tekton PipelineRun for model-intake-pipeline."""
    from app.config import (
        PIPELINE_NAME,
        PIPELINE_SERVICE_ACCOUNT,
        SHARED_WORKSPACE_PVC,
        MANIFESTS_CONFIGMAP,
        CUSTOM_MMLU_CONFIGMAP,
    )

    ns = namespace or PIPELINE_NAMESPACE
    body = {
        "apiVersion": "tekton.dev/v1",
        "kind": "PipelineRun",
        "metadata": {
            "name": name,
            "namespace": ns,
            "labels": {"app.kubernetes.io/created-by": "model-intake-ui",
                       "modelops.example.io/phase": "sandbox",
                       "modelops.example.io/asset-type": "llm-model"},
        },
        "spec": {
            "pipelineRef": {"name": PIPELINE_NAME},
            "params": [{"name": k, "value": v} for k, v in params.items() if v is not None],
            "taskRunTemplate": {"serviceAccountName": PIPELINE_SERVICE_ACCOUNT},
            "timeouts": {"pipeline": "8h0m0s"},
            "workspaces": [
                {
                    "name": "shared-workspace",
                    "persistentVolumeClaim": {"claimName": params.get("workspace-claim-name", SHARED_WORKSPACE_PVC)},
                },
                {"name": "manifests", "configMap": {"name": MANIFESTS_CONFIGMAP}},
                {"name": "custom-mmlu", "configMap": {"name": CUSTOM_MMLU_CONFIGMAP}},
            ],
        },
    }
    return custom_api().create_namespaced_custom_object(
        group="tekton.dev",
        version="v1",
        namespace=ns,
        plural="pipelineruns",
        body=body,
    )
