import hashlib
import json
import logging
import re
import time
from urllib.parse import urlsplit

from flask import Blueprint, current_app, render_template, request, redirect, url_for
from threading import BoundedSemaphore

from app.config import (
    PIPELINE_NAMESPACE,
    LIFECYCLE_PROFILE,
    DEFAULT_ADVISOR_ENDPOINT,
    DEFAULT_GPU_ISOLATION_POLICY,
    SELF_INTERNAL_URL,
)
from app.kubernetes.model_requests import create_pipeline_run, resolve_evalhub_host
from app.garak_profiles import GARAK_BENCHMARKS, normalize_profile_ids
from app.assets import get_all_asset_types
from app.services import configiq, modelguard

logger = logging.getLogger(__name__)

intake_bp = Blueprint("intake", __name__, url_prefix="/intake")
_modelguard_slots = BoundedSemaphore(2)


def _base_form_defaults():
    return {
        "model-source": "huggingface",
        "model-id": "ibm-granite/granite-3.3-2b-instruct",
        "model-tokenizer": "",
        "source-revision": "",
        "source-sha256": "",
        "source-host-allowlist": "huggingface.co,cdn-lfs.huggingface.co",
        "source-secret-name": "model-source-credentials",
        "evalhub-secret-name": "evalhub-credentials",
        "values-content-secret-name": "modelops-no-values",
        "model-name": "granite-2b",
        "model-version": "v1",
        "display-name": "",
        "lifecycle-profile": LIFECYCLE_PROFILE,
        "requested-by": "",
        "business-justification": "",
        "context-length": "32768",
        "concurrency": "4",
        "request-rate": "",
        "target-ttft": "",
        "target-throughput": "",
        "gpu-isolation-policy": DEFAULT_GPU_ISOLATION_POLICY,
        "deploy-maas": "false",
        "run-garak-benchmarks": "false",
        "garak-benchmark-id": "",
        "garak-fail-on-criteria": "false",
        "authorized-viewers": "",
        "access-role": "view",
        "promotion-namespace-0": "vllm-staging",
        "promotion-namespace-1": "",
        "s3-endpoint": "http://minio-service.s3-storage.svc.cluster.local:9000",
        "s3-bucket": "",
        "scan-s3-secret-name": "scan-s3-credentials",
        "result-s3-secret-name": "result-s3-credentials",
        "advisor-endpoint": DEFAULT_ADVISOR_ENDPOINT,
        "sandbox-namespace": PIPELINE_NAMESPACE,
    }


def _validate_model_source_uri(model_source, model_uri):
    errors = []
    if not model_uri:
        errors.append(("model-id", "Model URL is required."))
        return errors
    if model_source not in {"huggingface", "s3", "https", "oci"}:
        errors.append(("model-source", "Choose Hugging Face, S3, HTTPS, or OCI."))
    if model_source == "huggingface" and "://" in model_uri and not model_uri.startswith(("https://huggingface.co/", "hf://")):
        errors.append(("model-id", (
            "Use an org/model ID or a Hugging Face repository URL."
        ).format(model_uri)))
    if model_source == "s3" and not model_uri.startswith("s3://"):
        errors.append(("model-id", "S3 sources must use s3://bucket/key or s3://bucket/prefix."))
    if model_source == "https" and not (model_uri.startswith("https://") or model_uri == "secret://url"):
        errors.append(("model-id", "HTTPS sources must use https:// or secret://url."))
    if model_source == "https" and model_uri.startswith("https://"):
        parsed = urlsplit(model_uri)
        if parsed.query or parsed.username or parsed.password or parsed.fragment:
            errors.append(("model-id", "Put signed URL credentials in the source Secret; query strings and fragments are not accepted."))
    if model_source == "oci" and not model_uri:
        errors.append(("model-id", "Enter a registry image reference."))
    sha = (request.form.get("source-sha256") or "").strip()
    if sha and not re.fullmatch(r"(?:sha256:)?[0-9a-fA-F]{64}", sha):
        errors.append(("source-sha256", "Enter a 64-character SHA-256 digest, optionally prefixed with sha256:."))
    hosts = (request.form.get("source-host-allowlist") or "").strip()
    if hosts and any(not re.fullmatch(r"[A-Za-z0-9.-]+", host.strip()) for host in hosts.split(",")):
        errors.append(("source-host-allowlist", "Use comma-separated DNS host names without schemes or paths."))
    for field, label in (("source-secret-name", "model-source-credentials"),
                         ("scan-s3-secret-name", "scan-s3-credentials"),
                         ("result-s3-secret-name", "result-s3-credentials"),
                         ("evalhub-secret-name", "evalhub-credentials"),
                         ("values-content-secret-name", "modelops-no-values")):
        name = (request.form.get(field) or label).strip()
        if not re.fullmatch(r"[a-z0-9](?:[-a-z0-9]*[a-z0-9])?", name):
            errors.append((field, "Enter a valid Kubernetes Secret name."))
    return errors


def _k8s_name(value, fallback="model"):
    name = (value.split("/")[-1] if value else fallback).lower()
    name = re.sub(r"[._]", "-", name)
    name = re.sub(r"[^a-z0-9-]", "", name)
    name = re.sub(r"-+", "-", name).strip("-")
    return name or fallback


def _sanitize_oci_url(url):
    for prefix in ("https://", "http://", "docker://", "oci://"):
        if url.startswith(prefix):
            url = url[len(prefix):]
    return url


def _pipeline_params_from_form(form_data):
    model_source = form_data.get("model-source", "huggingface")
    model_uri = form_data.get("model-id", "").strip()
    if model_source == "oci":
        model_uri = _sanitize_oci_url(model_uri)

    model_name = _k8s_name(form_data.get("model-name") or model_uri, "model")
    staging_ns = (
        form_data.get("promotion-namespace-0", "").strip()
        or "vllm-staging"
    )

    tokenizer = form_data.get("model-tokenizer", "").strip()
    model_id = model_uri if model_source == "huggingface" else (tokenizer or model_name)
    isolation_policy = form_data.get("gpu-isolation-policy", DEFAULT_GPU_ISOLATION_POLICY) or DEFAULT_GPU_ISOLATION_POLICY
    if isolation_policy not in {"shared", "dedicated", "isolated"}:
        raise ValueError("Unsupported GPU isolation policy.")
    benchmarks_enabled = form_data.get("run-garak-benchmarks") == "true"
    params = {
        "model-source": model_source,
        "source-uri": model_uri,
        "source-revision": form_data.get("source-revision", "").strip(),
        "source-sha256": form_data.get("source-sha256", "").strip(),
        "source-host-allowlist": form_data.get("source-host-allowlist", "").strip() or "huggingface.co,cdn-lfs.huggingface.co",
        "source-secret-name": form_data.get("source-secret-name", "model-source-credentials").strip() or "model-source-credentials",
        "source-s3-endpoint": form_data.get("s3-endpoint", "").strip(),
        "model-id": model_id,
        "model-name": model_name,
        "model-version": form_data.get("model-version", "v1").strip() or "v1",
        "requested-by": form_data.get("requested-by", "").strip(),
        "target-namespace": PIPELINE_NAMESPACE,
        "staging-namespace": staging_ns,
        "context-length": form_data.get("context-length", "").strip() or "32768",
        "concurrency": form_data.get("concurrency", "").strip() or "4",
        "gpu-isolation-policy": isolation_policy,
        "allow-time-slicing": "true" if isolation_policy == "shared" else "false",
        "authorized-viewers": form_data.get("authorized-viewers", "").strip(),
        "access-role": form_data.get("access-role", "view") or "view",
        "release-name": model_name,
        "approval-api-url": SELF_INTERNAL_URL,
        "deploy-maas": "true" if form_data.get("deploy-maas") == "true" else "false",
        "run-garak-benchmarks": "true" if benchmarks_enabled else "false",
        "garak-benchmark-id": form_data["garak-benchmark-id"] if benchmarks_enabled else "",
        "garak-fail-on-criteria": form_data.get("garak-fail-on-criteria", "false") if benchmarks_enabled else "false",
        "scan-s3-secret-name": form_data.get("scan-s3-secret-name", "scan-s3-credentials").strip() or "scan-s3-credentials",
        "result-s3-secret-name": form_data.get("result-s3-secret-name", "result-s3-credentials").strip() or "result-s3-credentials",
        "evalhub-token-secret-name": form_data.get("evalhub-secret-name", "evalhub-credentials").strip() or "evalhub-credentials",
        "values-content-secret-name": form_data.get("values-content-secret-name", "modelops-no-values").strip() or "modelops-no-values",
        "workspace-claim-name": form_data.get("workspace-claim-name", "guidellm-output-pvc").strip() or "guidellm-output-pvc",
    }

    if "garak-owasp-profiles" in form_data:
        # Historical POST clients use the root pipeline's original parameter pair.
        params["run-garak-owasp"] = "true" if form_data.get("run-garak-owasp") == "true" else "false"
        params["garak-owasp-profiles"] = ",".join(form_data["garak-owasp-profiles"])

    if model_source == "oci" and model_uri:
        params["modelcar-image"] = model_uri

    for form_key, param_key in (
        ("advisor-endpoint", "advisor-endpoint"),
        ("gpu-count-override", "gpu-count-override"),
        ("source-host-allowlist", "source-host-allowlist"),
        ("artifact-cve-threshold", "artifact-cve-threshold"),
        ("guardrail-benchmarks", "guardrail-benchmarks"),
        ("guardrail-nemo-config", "guardrail-nemo-config"),
        ("guardrail-min-accuracy", "guardrail-min-accuracy"),
        ("openshift-console-domain", "openshift-console-domain"),
        ("s3-endpoint", "scan-s3-endpoint"),
        ("s3-endpoint", "s3-api-endpoint"),
        ("s3-bucket", "security-s3-bucket"),
        ("maas-gpu-count", "maas-gpu-count"),
        ("maas-runtime-image", "maas-runtime-image"),
        ("maas-authorized-group", "maas-authorized-group"),
    ):
        val = form_data.get(form_key, "").strip()
        if val:
            params[param_key] = val

    evalhub = resolve_evalhub_host()
    if evalhub:
        params["evalhub-url"] = evalhub

    return params


@intake_bp.route("/")
def type_select():
    from app.assets import get_all_asset_types
    return render_template("intake/type_select.html", asset_types=get_all_asset_types(), active_page="intake")


@intake_bp.route("/llm-model/")
def intake_form():
    return render_template(
        "intake/wizard.html", defaults=_base_form_defaults(), benchmarks=GARAK_BENCHMARKS,
        errors=[], error_fields=set(), start_step=0, active_page="intake",
    )


@intake_bp.post("/llm-model/configiq/recommend")
def configiq_recommend():
    headers = {"Cache-Control": "no-store"}
    try:
        if not request.is_json:
            raise configiq.RecommendationError("INVALID_REQUEST", "Send the recommendation as JSON.")
        raw = request.stream.read(4097)
        if len(raw) > 4096:
            raise configiq.RecommendationError("INVALID_REQUEST", "The recommendation request is too large.")
        try:
            fields = json.loads(raw)
        except (ValueError, RecursionError):
            raise configiq.RecommendationError("INVALID_REQUEST", "Send a valid JSON object.") from None
        payload = configiq.build_request(fields)
        result = configiq.recommend(current_app.config["CONFIGIQ_RECOMMEND_URL"],
                                   current_app.config["CONFIGIQ_TIMEOUT_SECONDS"], payload)
        return result, 200, headers
    except configiq.RecommendationError as exc:
        return {"status": "failed", "error": {"code": exc.code, "message": str(exc)}}, exc.status, headers


def _same_origin(actual, configured):
    try:
        origin = urlsplit(actual)
        expected = urlsplit(configured)
        if (origin.scheme not in {"http", "https"} or expected.scheme not in {"http", "https"}
                or not origin.hostname or not expected.hostname
                or origin.username is not None or origin.password is not None
                or expected.username is not None or expected.password is not None
                or origin.path or origin.query or origin.fragment
                or expected.path or expected.query or expected.fragment):
            return False
        origin_port = origin.port or (443 if origin.scheme == "https" else 80)
        expected_port = expected.port or (443 if expected.scheme == "https" else 80)
        return (origin.scheme == expected.scheme
                and origin.hostname.casefold() == expected.hostname.casefold()
                and origin_port == expected_port)
    except ValueError:
        return False


@intake_bp.post("/llm-model/modelguard/check")
def modelguard_license_check():
    headers = {"Cache-Control": "no-store"}
    origin = request.headers.get("Origin")
    expected_origin = current_app.config.get("INTAKE_PUBLIC_ORIGIN", "")
    if origin is not None:
        if origin == "null" or not _same_origin(origin, expected_origin):
            error = modelguard.LicenseCheckError("INVALID_ORIGIN")
            return {"status": "failed", "error": {"code": error.code, "message": str(error)}}, error.status, headers

    if not request.is_json:
        error = modelguard.LicenseCheckError("INVALID_JSON")
        return {"status": "failed", "error": {"code": error.code, "message": str(error)}}, error.status, headers
    raw = request.stream.read(modelguard.MAX_REQUEST_BYTES + 1)
    if len(raw) > modelguard.MAX_REQUEST_BYTES:
        error = modelguard.LicenseCheckError("INVALID_REQUEST")
        return {"status": "failed", "error": {"code": error.code, "message": str(error)}}, error.status, headers
    try:
        fields = modelguard._decode_json(raw)
    except (ValueError, UnicodeDecodeError, RecursionError):
        error = modelguard.LicenseCheckError("INVALID_JSON")
        return {"status": "failed", "error": {"code": error.code, "message": str(error)}}, error.status, headers
    try:
        fields = modelguard.build_request(fields)
    except modelguard.LicenseCheckError as error:
        return {"status": "failed", "error": {"code": error.code, "message": str(error)}}, error.status, headers

    if not _modelguard_slots.acquire(blocking=False):
        error = modelguard.LicenseCheckError("MODELGUARD_BUSY")
        return {"status": "failed", "error": {"code": error.code, "message": str(error)}}, error.status, headers
    try:
        try:
            result = modelguard.check_license(
                current_app.config.get("MODELGUARD_CHECK_URL", ""),
                current_app.config.get("MODELGUARD_TIMEOUT_SECONDS", "20"),
                current_app.config.get("MODELGUARD_API_KEY_FILE", ""),
                current_app.config.get("MODELGUARD_CA_FILE", ""),
                fields,
            )
            return result, 200, headers
        except modelguard.LicenseCheckError as exc:
            return {"status": "failed", "error": {"code": exc.code, "message": str(exc)}}, exc.status, headers
    finally:
        _modelguard_slots.release()


@intake_bp.route("/submit", methods=["POST"])
def submit():
    if request.form.get("asset-type", "llm-model") != "llm-model":
        return render_template(
            "intake/type_select.html", asset_types=get_all_asset_types(), active_page="intake",
        ), 400

    form_data = {**_base_form_defaults(), **request.form.to_dict()}

    model_source = form_data.get("model-source", "huggingface")
    model_uri = form_data.get("model-id", "").strip()
    model_name = form_data.get("model-name", "").strip()

    field_errors = _validate_model_source_uri(model_source, model_uri)
    if not model_name:
        field_errors.append(("model-name", "Model Name is required."))

    form_data["garak-benchmark-id"] = ""
    if form_data["run-garak-benchmarks"] == "true":
        policies = request.form.getlist("garak-fail-on-criteria")
        if len(policies) > 1 or form_data["garak-fail-on-criteria"] not in {"true", "false"}:
            field_errors.append(("garak-fail-on-criteria", "Choose a valid policy for failed EvalHub criteria."))
        # Older forms posted a plural field. A single value from either form is valid.
        current = request.form.getlist("garak-benchmark-id")
        legacy = request.form.getlist("garak-benchmark-ids")
        values = {value.strip() for value in current + legacy if value.strip()}
        if len(current) > 1 or len(legacy) > 1 or len(values) != 1 or not values.issubset(GARAK_BENCHMARKS):
            field_errors.append(("garak-benchmark-id", "Select one Garak benchmark ID from the list."))
        else:
            form_data["garak-benchmark-id"] = values.pop()

    legacy_fields = {"run-garak-owasp", "garak-owasp-profiles", "garak-owasp-profiles-present"}
    benchmark_fields = {"run-garak-benchmarks", "garak-benchmark-id", "garak-benchmark-id-present",
                        "garak-benchmark-ids", "garak-benchmark-ids-present", "garak-fail-on-criteria"}
    if legacy_fields.intersection(request.form):
        if benchmark_fields.intersection(request.form):
            field_errors.append(("garak-benchmark-id", "Use a single form version. Refresh the intake form and choose your benchmark again."))
        else:
            values = request.form.getlist("garak-owasp-profiles")
            if "garak-owasp-profiles-present" not in request.form and "garak-owasp-profiles" not in request.form:
                values = ["factual"]
            profiles, invalid = normalize_profile_ids(values)
            form_data["garak-owasp-profiles"] = profiles
            if invalid or (form_data.get("run-garak-owasp") == "true" and not profiles):
                field_errors.append(("garak-owasp-profiles", "Invalid legacy OWASP profile selection."))

    if field_errors:
        error_fields = {field for field, _ in field_errors}
        errors = [message for _, message in field_errors]
        start_step = 0 if "model-id" in error_fields or "model-name" in error_fields else (
            2 if error_fields.intersection({"garak-benchmark-id", "garak-owasp-profiles", "garak-fail-on-criteria"}) else 3
        )
        return render_template(
            "intake/wizard.html",
            defaults=form_data,
            benchmarks=GARAK_BENCHMARKS,
            errors=errors,
            error_fields=error_fields,
            start_step=start_step,
            active_page="intake",
        ), 400

    params = _pipeline_params_from_form(form_data)
    suffix = hashlib.sha256("{}{}".format(model_uri, time.time()).encode()).hexdigest()[:6]
    run_name = "{}-onboard-{}".format(params["model-name"], suffix)[:63]

    try:
        create_pipeline_run(run_name, params)
    except Exception as exc:
        logger.exception("failed to create PipelineRun")
        return render_template(
            "intake/wizard.html",
            defaults=form_data,
            benchmarks=GARAK_BENCHMARKS,
            errors=["Could not create pipeline run: {}".format(exc)],
            error_fields=set(),
            start_step=3,
            active_page="intake",
        ), 500

    return redirect(url_for("requests.request_detail", name=run_name))
