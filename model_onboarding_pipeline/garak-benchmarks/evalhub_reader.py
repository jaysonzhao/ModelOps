"""Read one existing, intake-bound Garak evaluation from an operator-configured EvalHub."""

import hashlib
import http.client
import json
import os
import re
import ssl
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import build_opener, HTTPRedirectHandler, HTTPSHandler, ProxyHandler, Request

from normalize_evalhub_result import benchmark_identity, indexed_rows, normalize, parse_document
from benchmark_reports import BENCHMARKS, COMPANION_ID, DIGEST, PROVIDERS, UID


CONFIG_ERROR = "EvalHub reader configuration is invalid."
LOOKUP_ERROR = "EvalHub lookup failed."
RESPONSE_ERROR = "EvalHub returned an invalid response."
AMBIGUOUS = "Multiple EvalHub jobs match this intake."
PROVENANCE_ERROR = "EvalHub job provenance does not match this intake."
TIMEOUT = "EvalHub job did not complete in time."
FAILED = "EvalHub job ended without a completed result."
INVALID_METRICS = "EvalHub returned an invalid benchmark result."
ERROR_REASONS = (CONFIG_ERROR, LOOKUP_ERROR, RESPONSE_ERROR, AMBIGUOUS, PROVENANCE_ERROR, TIMEOUT, FAILED, INVALID_METRICS)
MAX_RESPONSE = 2 * 1024 * 1024
POLL_SECONDS = 10
JOB_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,35}")


class EvaluationReadError(ValueError):
    def __init__(self, reason):
        self.reason = reason
        super().__init__(reason)


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def check(condition, reason):
    if not condition:
        raise EvaluationReadError(reason)


def configured_reader():
    url, token, tenant, owner, ca, timeout = (
        os.environ.get("EVALHUB_READER_" + key, "") for key in ("URL", "TOKEN", "TENANT", "OWNER", "CA", "POLL_TIMEOUT_SECONDS")
    )
    if not any((url, token, tenant, owner, ca, timeout)):
        return None
    check(all((url, token, tenant, owner)), CONFIG_ERROR)
    check(all(c.isascii() and 33 <= ord(c) <= 126 for c in url + token + tenant + owner), CONFIG_ERROR)
    timeout = timeout or "18000"
    check(re.fullmatch(r"[0-9]{1,5}", timeout) and 1 <= int(timeout) <= 18000, CONFIG_ERROR)
    discovery = os.environ.get("EVALHUB_READER_DISCOVERY_TIMEOUT_SECONDS") or "0"
    check(re.fullmatch(r"[0-9]{1,3}", discovery) and int(discovery) <= 300, CONFIG_ERROR)
    try:
        origin = urlsplit(url)
        check(origin.scheme == "https" and origin.hostname and origin.path in ("", "/")
              and not any(c in url for c in "@?#\\%") and (origin.port is None or 0 < origin.port < 65536),
              CONFIG_ERROR)
        tls = ssl.create_default_context()
        if ca:
            tls.load_verify_locations(cadata=ca)
    except (ValueError, OSError):
        raise EvaluationReadError(CONFIG_ERROR) from None
    opener = build_opener(ProxyHandler({}), NoRedirect(), HTTPSHandler(context=tls))
    headers = {"Authorization": "Bearer " + token, "X-Tenant": tenant, "Accept": "application/json"}
    return url.rstrip("/") + "/api/v1/evaluations/jobs", opener, headers, tenant, owner, int(timeout), int(discovery)


def get_document(opener, url, headers, timeout=10):
    try:
        with opener.open(Request(url, headers=headers, method="GET"), timeout=timeout) as response:
            check(response.status == 200 and response.geturl() == url, LOOKUP_ERROR)
            data = response.read(MAX_RESPONSE + 1)
    except (HTTPError, URLError, OSError, ValueError, http.client.HTTPException):
        raise EvaluationReadError(LOOKUP_ERROR) from None
    check(0 < len(data) <= MAX_RESPONSE, RESPONSE_ERROR)
    try:
        return data, parse_document(data)
    except (ValueError, RecursionError):
        raise EvaluationReadError(RESPONSE_ERROR) from None


def provenance(job, tag, tenant, owner, uid, digest, benchmark, *, list_entry=False):
    resource = job.get("resource")
    check(isinstance(resource, dict), PROVENANCE_ERROR)
    identity = resource.get("id")
    check(isinstance(identity, str) and JOB_ID.fullmatch(identity), PROVENANCE_ERROR)
    for field, expected in (("tenant", tenant), ("owner", owner)):
        if not list_entry or field in resource:
            check(resource.get(field) == expected, PROVENANCE_ERROR)
    if not list_entry or "tags" in job:
        tags = job.get("tags")
        check(isinstance(tags, list) and tag in tags, PROVENANCE_ERROR)
    if not list_entry or "custom" in job:
        custom = job.get("custom")
        check(isinstance(custom, dict), PROVENANCE_ERROR)
        for field, expected in (("modelops_intake_uid", uid), ("modelops_model_digest", digest)):
            if not list_entry or field in custom:
                check(custom.get(field) == expected, PROVENANCE_ERROR)
    profiles = job.get("benchmarks")
    collection = job.get("collection")
    if list_entry and profiles is None and collection is None:
        return identity, None, None
    check(profiles is None or isinstance(profiles, list), PROVENANCE_ERROR)
    if collection is not None:
        # collection.benchmarks contains overrides; the server resolves membership in status/results.
        check(not profiles and isinstance(collection, dict) and isinstance(collection.get("id"), str)
              and COMPANION_ID.fullmatch(collection["id"]), PROVENANCE_ERROR)
        plan = ("collection", collection["id"])
        status = job.get("status")
        check(status is None or isinstance(status, dict), PROVENANCE_ERROR)
        profiles = status.get("benchmarks") if status else None
        if profiles is None:
            return identity, None, plan
        check(isinstance(profiles, list) and len(profiles) <= 128, PROVENANCE_ERROR)
        try:
            keys = [benchmark_identity(row) for row in profiles]
        except ValueError:
            raise EvaluationReadError(PROVENANCE_ERROR) from None
        matches = [p for p, name in keys if p in PROVIDERS and name == benchmark]
        if not matches and status.get("state") != "completed":
            return identity, None, plan
    else:
        try:
            keys = tuple(indexed_rows(profiles, configuration=True))
        except ValueError:
            raise EvaluationReadError(PROVENANCE_ERROR) from None
        plan = ("inline", keys)
        matches = [p for p, name in keys if p in PROVIDERS and name == benchmark]
    check(len(matches) == 1, PROVENANCE_ERROR)
    return identity, matches[0], plan


def completed_record(data, job, uid, digest, benchmark, provider, artifact_uri):
    try:
        binding = {"schema": "modelops-evalhub-binding/1", "evaluation_id": job["resource"]["id"],
                   "provider_id": provider, "benchmark_id": benchmark, "intake_uid": uid, "model_digest": digest,
                   "job_sha256": hashlib.sha256(data).hexdigest(), "artifact_uri": artifact_uri}
        return normalize(data, json.dumps(binding).encode(), benchmark, live=True)
    except (ValueError, KeyError, TypeError, OverflowError, RecursionError):
        raise EvaluationReadError(INVALID_METRICS) from None


def read_completed_benchmark(intake_uid, model_digest, benchmark_id):
    """Return normalized evidence, or None only for no configuration or a definitive empty lookup."""
    check(isinstance(intake_uid, str) and UID.fullmatch(intake_uid) and isinstance(model_digest, str)
          and DIGEST.fullmatch(model_digest) and benchmark_id in BENCHMARKS, PROVENANCE_ERROR)
    configured = configured_reader()
    if configured is None:
        return None
    base, opener, headers, tenant, owner, timeout, discovery = configured
    tag = f"modelops-{intake_uid}-{benchmark_id}"
    query = urlencode({"tags": tag, "owner": owner, "limit": 25, "offset": 0})
    start = time.monotonic()
    deadline = start + timeout
    discovery_deadline = min(deadline, start + discovery)
    remaining = timeout
    while remaining > 0:
        _, page = get_document(opener, base + "?" + query, headers, timeout=min(10, remaining))
        total, items = page.get("total_count"), page.get("items")
        check(type(total) is int and total >= 0 and isinstance(items, list) and not page.get("errors"), RESPONSE_ERROR)
        check(total <= 1, AMBIGUOUS)
        check(not page.get("next") and len(items) == total, RESPONSE_ERROR)
        if items:
            break
        wait = discovery_deadline - time.monotonic()
        if wait <= 0:
            return None
        if remaining == timeout:
            print(f"No matching EvalHub job yet. Checking for registration for up to {min(timeout, discovery)} seconds.", flush=True)
        # Even a short total budget should allow a second lookup.
        time.sleep(min(POLL_SECONDS, timeout / 2, wait))
        remaining = deadline - time.monotonic()
    else:
        # The whole polling budget expired after an empty list. Preserve fallback to staged evidence.
        return None
    check(isinstance(items[0], dict), RESPONSE_ERROR)
    args = tag, tenant, owner, intake_uid, model_digest, benchmark_id
    job_id, provider, plan = provenance(items[0], *args, list_entry=True)
    url = base + "/" + job_id
    while (remaining := deadline - time.monotonic()) > 0:
        data, job = get_document(opener, url, headers, timeout=min(10, remaining))
        detail_id, detail_provider, detail_plan = provenance(job, *args)
        check(detail_id == job_id and (plan is None or plan == detail_plan)
              and (provider is None or detail_provider is None or provider == detail_provider), PROVENANCE_ERROR)
        plan, provider = detail_plan, detail_provider or provider
        status = job.get("status")
        check(isinstance(status, dict), RESPONSE_ERROR)
        state = status.get("state")
        if state == "completed":
            return completed_record(data, job, intake_uid, model_digest, benchmark_id, provider, url)
        if state in ("failed", "cancelled", "partially_failed"):
            raise EvaluationReadError(FAILED)
        check(state in ("pending", "running"), RESPONSE_ERROR)
        remaining = deadline - time.monotonic()
        if remaining > 0:
            time.sleep(min(POLL_SECONDS, remaining))
    raise EvaluationReadError(TIMEOUT)
