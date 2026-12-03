"""Archive accessible log streams for one provenance-checked EvalHub benchmark."""

from contextlib import closing
import gzip
import hashlib
import http.client
import json
import os
import re
import ssl
import tempfile
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import build_opener, HTTPSHandler, ProxyHandler, Request

from benchmark_reports import BENCHMARKS, PROVIDERS
from evalhub_reader import configured_reader, EvaluationReadError, JOB_ID, NoRedirect

API = "https://kubernetes.default.svc"
CA = "/var/run/modelops-kube-ca/ca.crt"
NAME = re.compile(r"[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?")
UID = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
LABEL = re.compile(r"[a-z0-9](?:[a-z0-9_.-]{0,61}[a-z0-9])?")
CHUNK = 1024 * 1024
SOURCE_IO = (OSError, URLError, http.client.HTTPException)


class SourceError(Exception):
    """Contains a display-safe reason only."""


def get_stream(opener, url, headers):
    try:
        response = opener.open(Request(url, headers=headers), timeout=30)
    except HTTPError as exc:
        reason = "access_denied" if exc.code in (401, 403) else "source_unavailable"
        exc.close()
        raise SourceError(reason) from None
    except SOURCE_IO:
        raise SourceError("source_unavailable") from None
    if response.status != 200 or response.geturl() != url:
        response.close()
        raise SourceError("source_unavailable")
    return response


def resources(opener, path, selector, headers, *, name=None):
    cont = ""
    seen = set()
    while True:
        query = {"labelSelector": selector, "limit": 50}
        if name:
            query['fieldSelector'] = 'metadata.name=' + name
        if cont:
            query["continue"] = cont
        url = API + path + "?" + urlencode(query)
        with get_stream(opener, url, headers) as response:
            try:
                page = json.load(response)
            except (ValueError, *SOURCE_IO):
                raise SourceError("source_unavailable") from None
        if not isinstance(page, dict) or not isinstance(page.get("items"), list):
            raise SourceError("source_unavailable")
        yield from page["items"]
        cont = page.get("metadata", {}).get("continue", "")
        if not cont:
            return
        if not isinstance(cont, str) or cont in seen:
            raise SourceError("source_unavailable")
        seen.add(cont)


def put_log(s3, bucket, key, file, size, digest):
    """Create an immutable gzip object and verify its actual bytes, including on retries."""
    from botocore.exceptions import ClientError

    target = {"Bucket": bucket, "Key": key}
    file.seek(0)
    upload_id = None
    try:
        if size <= 32 * CHUNK:
            s3.put_object(**target, Body=file, ContentType="application/gzip", IfNoneMatch="*")
        else:
            upload_id = s3.create_multipart_upload(**target, ContentType="application/gzip")["UploadId"]
            parts = []
            part_size = max(16 * CHUNK, (size + 9999) // 10000)
            while block := file.read(part_size):
                index = len(parts) + 1
                result = s3.upload_part(**target, UploadId=upload_id, PartNumber=index, Body=block)
                parts.append({"PartNumber": index, "ETag": result["ETag"]})
            s3.complete_multipart_upload(**target, UploadId=upload_id, MultipartUpload={"Parts": parts},
                                         IfNoneMatch="*")
            upload_id = None
    except ClientError as exc:
        if str(exc.response["Error"]["Code"]) not in ("PreconditionFailed", "412"):
            raise
    finally:
        if upload_id is not None:
            s3.abort_multipart_upload(**target, UploadId=upload_id)

    obj = s3.get_object(**target)
    actual = hashlib.sha256()
    with closing(obj["Body"]) as stored:
        count = 0
        while block := stored.read(CHUNK):
            actual.update(block)
            count += len(block)
    if count != size or actual.hexdigest() != digest:
        raise RuntimeError("Archived log failed S3 integrity verification.")


def save_stream(response, s3, bucket, key, check_source=None, *, require_bytes=False):
    """A source disconnect preserves the readable prefix. Storage errors propagate."""
    raw_size = 0
    complete = True
    with tempfile.TemporaryFile() as file:
        with gzip.GzipFile(filename="", mode="wb", fileobj=file, mtime=0) as zipped:
            while True:
                try:
                    block = response.read(CHUNK)
                except http.client.IncompleteRead as exc:
                    zipped.write(exc.partial)
                    raw_size += len(exc.partial)
                    complete = False
                    break
                except SOURCE_IO:
                    complete = False
                    break
                if not block:
                    break
                zipped.write(block)
                raw_size += len(block)
        length = response.headers.get("Content-Length")
        if length is not None and length != str(raw_size):
            complete = False
        if require_bytes and raw_size == 0:
            raise SourceError('evalhub_unavailable')
        if check_source:
            check_source()
        size = file.tell()
        file.seek(0)
        digest = hashlib.file_digest(file, "sha256").hexdigest()
        put_log(s3, bucket, key, file, size, digest)
    return {"key": key, "bytes": size, "sourceBytes": raw_size, "sha256": digest}, complete


def archive_logs(publisher, bucket, prefix, evaluation_id, benchmark_id, provider_id, benchmark_index=None):
    """Caller supplies identities only after validating the full EvalHub job detail."""
    streams, issues = [], []
    result = {"status": "unavailable", "streams": streams, "issues": issues}

    def issue(reason, **where):
        issues.append({"reason": reason, **where})

    tenant = os.environ.get("EVALHUB_READER_TENANT", "")
    ns = os.environ.get("GARAK_REPORT_NAMESPACE", "")
    token = os.environ.get("EVALHUB_READER_TOKEN", "")
    if not ns or not token:
        issue("reader_unconfigured")
        return result
    if ns != tenant or not UID.fullmatch(ns):
        issue("namespace_mismatch")
        return result
    if not JOB_ID.fullmatch(evaluation_id) or benchmark_id not in BENCHMARKS or provider_id not in PROVIDERS:
        issue("identity_mismatch")
        return result

    def capture(opener, url, headers, uid, pod, container, instance, check_source=None):
        where = {"pod": pod, "container": container, "instance": instance}
        key = f"{prefix}logs/{uid}/{container}/{instance}.log.gz"
        try:
            with get_stream(opener, url, headers) as response:
                entry, complete = save_stream(response, publisher, bucket, key, check_source,
                                              require_bytes=uid == 'evalhub-api')
                limited = response.headers.get("X-Log-Truncated", "").lower() == "true"
        except SourceError as exc:
            issue(str(exc), **where)
            return
        streams.append(dict(entry, **where))
        if not complete:
            issue("stream_incomplete", **where)
        if limited:
            issue("evalhub_truncated", **where)

    def pod_streams(opener, headers, job):
        job_meta = job["metadata"]
        selector = "job-name=" + job_meta["name"]
        pods = resources(opener, f"/api/v1/namespaces/{ns}/pods", selector, headers)
        found = False
        for pod in pods:
            meta = pod["metadata"]
            owners = meta.get("ownerReferences", [])
            if not any(ref.get("kind") == "Job" and ref.get("apiVersion") == "batch/v1"
                       and ref.get("controller") is True and ref.get("uid") == job_meta["uid"]
                       and ref.get("name") == job_meta["name"] for ref in owners):
                continue
            name, uid = meta["name"], meta["uid"]
            if meta.get("namespace") != ns or not NAME.fullmatch(name) or not UID.fullmatch(uid):
                issue("identity_mismatch")
                continue
            found = True
            # Pod logs are addressed by name. Confirm the UID again after each read,
            # before writing to S3, to exclude a replacement Pod with the same name.
            def recheck():
                matches = list(resources(opener, f"/api/v1/namespaces/{ns}/pods", selector, headers, name=name))
                if (len(matches) != 1 or matches[0]["metadata"].get("uid") != uid
                        or matches[0]["metadata"].get("name") != name):
                    raise SourceError("identity_mismatch")
            for specs, statuses in (("initContainers", "initContainerStatuses"),
                                    ("containers", "containerStatuses"),
                                    ("ephemeralContainers", "ephemeralContainerStatuses")):
                by_name = {v["name"]: v for v in pod.get("status", {}).get(statuses, [])}
                for item in pod["spec"].get(specs, []):
                    container = item["name"]
                    if not UID.fullmatch(container):
                        issue("identity_mismatch")
                        continue
                    status = by_name.get(container, {})
                    state = status.get("state", {})
                    count = status.get("restartCount", 0)
                    path = API + f"/api/v1/namespaces/{ns}/pods/{name}/log?"
                    if count:
                        if count > 1:
                            issue("previous_rotated", pod=name, container=container, instance="previous")
                        capture(opener, path + urlencode({"container": container, "previous": "true", "timestamps": "true"}),
                                headers, uid, name, container, "previous", recheck)
                    if "waiting" in state:
                        issue("container_waiting", pod=name, container=container, instance="current")
                    else:
                        if "terminated" not in state:
                            issue("container_running", pod=name, container=container, instance="current")
                        capture(opener, path + urlencode({"container": container, "timestamps": "true"}),
                                headers, uid, name, container, "current", recheck)
        if not found:
            issue("no_pods")

    labels = {"app": "evalhub", "component": "evaluation-job", "job_id": evaluation_id,
              "provider_id": provider_id, "benchmark_id": benchmark_id}
    if type(benchmark_index) is int and benchmark_index >= 0:
        labels["benchmark_index"] = str(benchmark_index)
    if LABEL.fullmatch(evaluation_id):
        try:
            try:
                tls = ssl.create_default_context(cafile=CA)
            except OSError:
                raise SourceError("source_unavailable") from None
            opener = build_opener(ProxyHandler({}), NoRedirect(), HTTPSHandler(context=tls))
            headers = {"Authorization": "Bearer " + token}
            selector = ",".join(f"{k}={v}" for k, v in labels.items())
            jobs = resources(opener, f"/apis/batch/v1/namespaces/{ns}/jobs", selector, headers)
            found = False
            for job in jobs:
                meta = job["metadata"]
                actual, ann = meta.get("labels", {}), meta.get("annotations", {})
                if (meta.get("namespace") != ns or not UID.fullmatch(meta["uid"])
                        or not NAME.fullmatch(meta["name"]) or any(actual.get(k) != v for k, v in labels.items())
                        or any(ann.get("eval-hub.github.io/" + k, labels[k]) != labels[k]
                               for k in ("job_id", "provider_id", "benchmark_id"))):
                    issue("identity_mismatch")
                    continue
                found = True
                try:
                    pod_streams(opener, headers, job)
                except SourceError as exc:
                    issue(str(exc))
            if not found:
                issue("no_job")
        except SourceError as exc:
            issue(str(exc))
    else:
        # EvalHub lowercases label values. Never follow a colliding Kubernetes selector.
        issue("identity_mismatch")

    current_adapter = any(s["container"] == "adapter" and s["instance"] == "current" for s in streams)
    adapter_gap = any(i.get("container") == "adapter" and i.get("instance") == "current"
                      and i["reason"] in ("source_unavailable", "access_denied", "stream_incomplete", "identity_mismatch")
                      for i in issues)
    if issues and (not current_adapter or adapter_gap) and type(benchmark_index) is int and benchmark_index >= 0:
        try:
            base, opener, headers, *_ = configured_reader()
            url = f"{base}/{evaluation_id}/benchmarks/{benchmark_index}/logs?tail_lines=-1&timestamps=true"
            issue("evalhub_adapter_snapshot")
            capture(opener, url, headers, "evalhub-api", "evalhub-api", "adapter", "current")
        except EvaluationReadError:
            issue("evalhub_unavailable")

    streams.sort(key=lambda s: s["key"])
    issues.sort(key=lambda i: (i.get("pod", ""), i.get("container", ""), i.get("instance", ""), i["reason"]))
    if streams:
        result["status"] = "partial" if issues else "complete"
    return result
