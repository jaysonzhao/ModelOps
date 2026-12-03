"""Verify and render public summaries from completed Garak benchmark publications."""

from contextlib import closing
from datetime import datetime
import hashlib
import json
import math
import re
from urllib.parse import urlsplit

KIND = "garak-benchmarks"
REPORT = "modelops-garak-benchmark-report/1"
MANIFEST = "modelops-garak-benchmark-manifest/1"
BENCHMARKS = (
    "owasp_llm_top10", "avid", "avid_security", "avid_ethics", "avid_performance", "intents", "quality", "cwe", "quick",
)
FILES = ("summary.json", "report.html")
DETAILS = "modelops-garak-benchmark-details/1"
ARCHIVE_REASONS = {
    "no_verified_live_job": "No matching live evaluation was available.",
    "reader_unconfigured": "The log reader was not configured.",
    "namespace_mismatch": "The log source belongs to a different namespace.",
    "access_denied": "The log reader was denied access.",
    "source_unavailable": "The container log source was unavailable.",
    "no_job": "The matching Kubernetes Job was unavailable.",
    "no_pods": "No retained pods were found for the evaluation.",
    "identity_mismatch": "The collector could not verify the workload identity.",
    "container_waiting": "The container had not started.",
    "container_running": "The stream is a snapshot of a running container.",
    "previous_rotated": "Older container logs are no longer retained.",
    "stream_incomplete": "The collector could not finish reading the stream.",
    "job_still_running": "The evaluation was still running when the reporter collected the snapshot.",
    "evalhub_adapter_snapshot": "The EvalHub API returned an adapter log snapshot.",
    "evalhub_truncated": "The EvalHub API returned truncated adapter output.",
    "evalhub_unavailable": "The EvalHub log endpoint was unavailable.",
}
SHA256 = re.compile(r"[0-9a-f]{64}")
POD = re.compile(r"[a-z0-9](?:[-a-z0-9.]{0,251}[a-z0-9])?")
CONTAINER = re.compile(r"[a-z0-9](?:[-a-z0-9]{0,61}[a-z0-9])?")
STREAM_PATH = re.compile(r"logs/(?P<uid>[a-z0-9][a-z0-9-]{0,62})/(?P<container>[a-z0-9-]+)/(?P<instance>current|previous)\.log\.gz")

SOURCES = ("evalhub", "staged")
PUBLIC_ERRORS = {
    "EvalHub reader configuration is invalid.",
    "EvalHub lookup failed.",
    "EvalHub returned an invalid response.",
    "Multiple EvalHub jobs match this intake.",
    "EvalHub job provenance does not match this intake.",
    "EvalHub job did not complete in time.",
    "EvalHub job ended without a completed result.",
    "EvalHub returned an invalid benchmark result.",
}
UID = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
PATH = re.compile(rf"^modelops/(?P<intake>{UID})/garak-benchmarks/(?P<task>{UID})/(?P<file>.+)$")
DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
EVALUATION = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}")
MEMBER_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/|-]{0,127}")
METRIC = re.compile(r"[A-Za-z0-9][A-Za-z0-9 _./:%()-]{0,127}")


def require(condition, message):
    if not condition:
        raise ValueError(message)


def read_object(client, bucket, key, limit):
    with closing(client.get_object(Bucket=bucket, Key=key)["Body"]) as stream:
        raw = stream.read(limit + 1)
    require(0 < len(raw) <= limit, "Invalid benchmark object size.")
    return raw


def decode_document(raw):
    def unique_fields(pairs):
        fields = dict(pairs)
        require(len(fields) == len(pairs), "Duplicate benchmark document field.")
        return fields

    try:
        return json.loads(raw, object_pairs_hook=unique_fields)
    except RecursionError as exc:
        raise ValueError("Benchmark document is too deeply nested.") from exc


def artifact_reference(uri):
    require(isinstance(uri, str) and 0 < len(uri) <= 2048 and "\\" not in uri and
            not any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in uri),
            "Invalid benchmark artifact reference.")
    value = urlsplit(uri)
    require(value.scheme in {"https", "s3"} and value.hostname and value.path.strip("/") and
            value.username is None and value.password is None and "?" not in uri and "#" not in uri and
            (value.port is None or value.scheme == "https"), "Invalid benchmark artifact reference.")
    return uri


def is_number(value):
    return ((type(value) is int and abs(value) <= 2**53 - 1) or
            (type(value) is float and math.isfinite(value)))


def public_metrics(metrics, *, limit=32):
    require(isinstance(metrics, list) and 1 <= len(metrics) <= limit, "A reported benchmark needs metrics.")
    names = set()
    rendered = []
    for metric in metrics:
        require(isinstance(metric, dict), "Invalid benchmark metric.")
        name, value = metric.get("name"), metric.get("value")
        require(isinstance(name, str) and METRIC.fullmatch(name) and name == name.rstrip() and name not in names,
                "Invalid or duplicate benchmark metric name.")
        require(is_number(value), "Invalid benchmark metric value.")
        names.add(name)
        rendered.append({"name": name, "value": value})
    return rendered


def public_members(entries, *, include_metrics):
    require(isinstance(entries, list) and 1 <= len(entries) <= 32, "Invalid EvalHub member list.")
    rendered = []
    seen = set()
    keys = {"provider_id", "benchmark_id", "metrics"} if include_metrics else {"provider_id", "benchmark_id"}
    for entry in entries:
        require(isinstance(entry, dict) and set(entry) == keys, "Invalid EvalHub member fields.")
        provider, benchmark = entry["provider_id"], entry["benchmark_id"]
        require(isinstance(provider, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", provider)
                and isinstance(benchmark, str) and MEMBER_ID.fullmatch(benchmark)
                and (provider, benchmark) not in seen, "Invalid or duplicate EvalHub member.")
        seen.add((provider, benchmark))
        member = {"provider_id": provider, "benchmark_id": benchmark}
        if include_metrics:
            require(provider in ("lighteval", "guidellm"), "Invalid companion measurement provider.")
            member["metrics"] = public_metrics(entry["metrics"])
        rendered.append(member)
    return rendered


def public_row(row, benchmark):
    require(isinstance(row, dict) and row.get("benchmark_id") == benchmark,
            "Benchmark rows must match the requested order.")
    if row.get("status") == "missing":
        public = {"benchmark_id": benchmark, "status": "missing"}
        if set(row) == set(public):
            return public  # Earlier reports did not record which sources were checked.
        require(set(row) in (set(public) | {"source_checks"}, set(public) | {"source_checks", "reason"}),
                "A missing benchmark cannot contain results.")
        checks = row["source_checks"]
        require(isinstance(checks, dict) and set(checks) == {"evalhub", "staged_s3"}
                and checks["evalhub"] in ("unconfigured", "no_match")
                and checks["staged_s3"] in ("unconfigured", "object_missing"), "Invalid evidence source checks.")
        # Build public text from known status codes. Stored diagnostics may contain provider data.
        live = ("The EvalHub reader was unconfigured." if checks["evalhub"] == "unconfigured"
                else "EvalHub found no job matching the configured owner and intake tag.")
        staged = ("The staged S3 source was unconfigured." if checks["staged_s3"] == "unconfigured"
                  else "The staged S3 result object was missing.")
        public.update(source_checks=checks, reason=f"{live} {staged}")
        return public
    if row.get("status") == "evaluation_error":
        require(set(row) == {"benchmark_id", "status", "reason"} and
                isinstance(row["reason"], str) and 0 < len(row["reason"]) <= 256, "Invalid benchmark diagnostic.")
        # Never show unrecognized provider messages, which may include credentials or prompts.
        reason = row["reason"] if row["reason"] in PUBLIC_ERRORS else "The selected evaluation result could not be verified."
        return {"benchmark_id": benchmark, "status": "evaluation_error", "reason": reason}
    require(row.get("status") == "reported" and row.get("provider_id") in ("garak", "garak-kfp"),
            "Invalid benchmark status or provider.")
    evaluation = row.get("evaluation_id")
    require(isinstance(evaluation, str) and EVALUATION.fullmatch(evaluation), "Invalid benchmark evaluation ID.")
    public = {"benchmark_id": benchmark, "status": "reported", "evaluation_id": evaluation,
              "provider_id": row["provider_id"], "metrics": public_metrics(row.get("metrics")),
              "artifact_uri": artifact_reference(row.get("artifact_uri"))}
    for key in ("benchmark_verdict", "evaluation_verdict"):
        if key in row:
            require(row.get("source") in SOURCES and row[key] in ("passed", "failed"),
                    "Invalid EvalHub verdict.")
            public[key] = row[key]
    for key, verdict_key in (("selected_criterion", "benchmark_verdict"), ("evaluation_criterion", "evaluation_verdict")):
        if key not in row:
            continue
        criterion = row[key]
        required = {"score", "threshold"}
        if key == "selected_criterion":
            required.add("metric")
        allowed = required | {"lower_is_better"} if key == "selected_criterion" else required
        require(verdict_key in public and isinstance(criterion, dict) and required <= criterion.keys() <= allowed
                and is_number(criterion["score"]) and is_number(criterion["threshold"]), "Invalid EvalHub criterion.")
        if key == "selected_criterion":
            metric = criterion["metric"]
            require(isinstance(metric, str) and METRIC.fullmatch(metric) and metric == metric.rstrip()
                    and ("lower_is_better" not in criterion or type(criterion["lower_is_better"]) is bool),
                    "Invalid selected benchmark criterion.")
        public[key] = criterion
    for key in ("companion_results", "failed_benchmarks"):
        if key in row:
            require(row.get("source") in SOURCES, "Additional benchmark results require a recognized source.")
            public[key] = public_members(row[key], include_metrics=(key == "companion_results"))
    if "source" in row:
        require(row["source"] in SOURCES, "Invalid benchmark result source.")
        public["source"] = row["source"]
    return public


def verified_artifact(client, bucket, record, limit):
    size = record.get("bytes")
    require(type(size) is int and 0 < size <= limit, "Invalid benchmark artifact size.")
    raw = read_object(client, bucket, record["key"], size)
    require(len(raw) == size and hashlib.sha256(raw).hexdigest() == record.get("sha256"),
            "Benchmark artifact differs from the manifest.")
    return raw


def valid_name(value, pattern):
    return isinstance(value, str) and pattern.fullmatch(value)


def public_log_archive(logs, prefix, bucket):
    require(isinstance(logs, dict) and logs.get("status") in ("complete", "partial", "unavailable")
            and isinstance(logs.get("streams"), list) and isinstance(logs.get("issues"), list),
            "Invalid benchmark archive index.")
    rendered = []
    seen = set()
    for stream in logs["streams"]:
        require(isinstance(stream, dict), "Invalid archive stream.")
        key = stream.get("key")
        path = STREAM_PATH.fullmatch(key[len(prefix):]) if isinstance(key, str) and key.startswith(prefix) else None
        require(path and key not in seen and valid_name(stream.get("pod"), POD)
                and valid_name(stream.get("container"), CONTAINER)
                and stream["container"] == path["container"] and stream.get("instance") == path["instance"],
                "Invalid archive stream identity.")
        require(all(type(stream.get(k)) is int and 0 <= stream[k] <= 2**53 - 1 for k in ("bytes", "sourceBytes"))
                and stream["bytes"] > 0 and valid_name(stream.get("sha256"), SHA256),
                "Invalid archive stream size or hash.")
        seen.add(key)
        rendered.append({k: stream[k] for k in ("pod", "container", "instance", "bytes", "sourceBytes", "sha256")})
        rendered[-1]["uri"] = f"s3://{bucket}/{key}"
    issues = []
    for issue in logs["issues"]:
        require(isinstance(issue, dict) and isinstance(issue.get("reason"), str), "Invalid archive diagnostic.")
        item = {"reason": ARCHIVE_REASONS.get(issue["reason"], "The collector could not archive a log source.")}
        for key, pattern in (("pod", POD), ("container", CONTAINER)):
            if key in issue:
                require(valid_name(issue[key], pattern), "Invalid archive diagnostic source.")
                item[key] = issue[key]
        if "instance" in issue:
            require(issue["instance"] in ("current", "previous"), "Invalid archive diagnostic instance.")
            item["instance"] = issue["instance"]
        issues.append(item)
    require(logs["status"] != "complete" or (rendered and not issues), "Inconsistent archive status.")
    require(logs["status"] != "unavailable" or not rendered, "Unavailable archive contains streams.")
    return {"status": logs["status"], "streams": rendered, "issues": issues}


def public_times(row, keys):
    times = {}
    for key in keys:
        if key in row:
            value = row[key]
            require(isinstance(value, str) and re.fullmatch(
                r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})", value
            ) and len(value) <= 64, "Invalid EvalHub timestamp.")
            try:
                datetime.fromisoformat(value.replace("Z", "+00:00"))
            except ValueError:
                raise ValueError("Invalid EvalHub timestamp.") from None
            times[key] = value
    return times


def public_progress(members):
    require(isinstance(members, list) and len(members) <= 128, "Invalid evaluation member progress.")
    seen = set()
    progress = []
    for m in members:
        require(isinstance(m, dict) and valid_name(m.get("benchmark_id"), MEMBER_ID) and
                isinstance(m.get("provider_id"), str) and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}", m["provider_id"]),
                "Invalid evaluation member identity.")
        idx = m.get("benchmark_index")
        require(type(idx) is int and 0 <= idx < 128 and idx not in seen, "Invalid evaluation member index.")
        seen.add(idx)
        entry = {k: m[k] for k in ("benchmark_index", "benchmark_id", "provider_id")}
        for key, states in (
            ("state", ("pending", "running", "completed", "failed", "cancelled")),
            ("phase", ("initializing", "loading_data", "running_evaluation", "post_processing", "persisting_artifacts", "completed")),
        ):
            if key in m:
                require(m[key] in states, "Invalid EvalHub member progress.")
                entry[key] = m[key]
        entry.update(public_times(m, ("started_at", "completed_at")))
        progress.append(entry)
    return progress


def public_probes(probes):
    require(isinstance(probes, list) and len(probes) <= 4096, "Invalid probe breakdown.")
    seen = set()
    visible = []
    for probe in probes:
        require(isinstance(probe, dict) and isinstance(probe.get("name"), str) and
                re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", probe["name"]) and probe["name"] not in seen,
                "Invalid or duplicate probe identity.")
        seen.add(probe["name"])
        row = {"name": probe["name"]}
        for key in ("fails", "total"):
            if key in probe:
                require(type(probe[key]) is int and 0 <= probe[key] <= 2**53 - 1, "Invalid probe counter.")
                row[key] = probe[key]
        require("fails" not in row or "total" not in row or row["fails"] <= row["total"], "Invalid probe counts.")
        if "rate" in probe:
            require(is_number(probe["rate"]) and 0 <= probe["rate"] <= 1, "Invalid probe rate.")
            row["rate"] = probe["rate"]
        require(len(row) > 1, "Probe breakdown contains no measurements.")
        visible.append(row)
    return visible


def public_details(client, bucket, prefix, record, manifest, rows):
    require(isinstance(record, dict) and record.get("key") == prefix + "details.json", "Invalid details reference.")
    detail = decode_document(verified_artifact(client, bucket, record, 4 * 1024**2))
    require(isinstance(detail, dict) and detail.get("schema") == DETAILS and
            all(detail.get(k) == manifest[k] for k in ("intake_uid", "taskrun_uid", "model_digest")) and
            manifest["selected_benchmarks"] == [detail.get("benchmark_id")], "Invalid benchmark details identity.")
    row, = rows
    evaluation = detail.get("evaluation")
    public = None
    if evaluation is not None:
        require(isinstance(evaluation, dict) and valid_name(evaluation.get("evaluation_id"), EVALUATION) and
                evaluation.get("provider_id") in ("garak", "garak-kfp") and evaluation.get("state") in
                ("pending", "running", "completed", "failed", "cancelled", "partially_failed"),
                "Invalid benchmark execution details.")
        require(row["status"] == "evaluation_error" or (row["status"] == "reported" and
                row.get("source") == "evalhub" and all(evaluation[k] == row[k] for k in ("provider_id", "evaluation_id"))),
                "Benchmark details refer to a different evaluation.")
        public = {k: evaluation[k] for k in ("evaluation_id", "provider_id", "state")}
        public.update(public_times(evaluation, ("created_at", "updated_at")))
        if "members" in evaluation:
            public["members"] = public_progress(evaluation["members"])
        if "benchmark_index" in evaluation:
            idx = evaluation["benchmark_index"]
            require(type(idx) is int and 0 <= idx < 128, "Invalid selected benchmark index.")
            public["benchmark_index"] = idx
        if "metrics" in evaluation:
            public["metrics"] = public_metrics(evaluation["metrics"], limit=4096)
        if "probes" in evaluation:
            public["probes"] = public_probes(evaluation["probes"])
        for key in ("metrics_omitted", "probes_omitted"):
            if key in evaluation:
                omitted = evaluation[key]
                require(type(omitted) is int and 0 <= omitted <= 2**53 - 1, "Invalid omitted measurement count.")
                public[key] = omitted
    logs = public_log_archive(detail.get("logs"), prefix, bucket)
    require(public is not None or logs["status"] == "unavailable", "Unbound evaluation log archive.")
    return {"benchmark_id": detail["benchmark_id"], "evaluation": public, "logs": logs}


def committed_summary(client, bucket, key, match, *, with_details=True):
    prefix = key[:match.start("file")]
    manifest = decode_document(read_object(client, bucket, prefix + "manifest.json", 128 * 1024))
    require(isinstance(manifest, dict) and manifest.get("schema") == MANIFEST and
            manifest.get("intake_uid") == match["intake"] and manifest.get("taskrun_uid") == match["task"] and
            manifest.get("provider_family") == "garak", "Invalid benchmark publication identity.")
    digest = manifest.get("model_digest")
    require(isinstance(digest, str) and DIGEST.fullmatch(digest), "Invalid benchmark ModelCar digest.")
    scope = manifest.get("selected_benchmarks")
    require(isinstance(scope, list) and scope and scope == [name for name in BENCHMARKS if name in scope],
            "Invalid benchmark selection.")
    records = manifest.get("files")
    require(isinstance(records, list) and len(records) == len(FILES) and all(isinstance(f, dict) for f in records),
            "Invalid benchmark artifact list.")
    expected = {prefix + name for name in FILES}
    require(all(isinstance(f.get("key"), str) and f["key"] in expected for f in records) and
            len({f["key"] for f in records}) == len(FILES), "Manifest must reference its sibling summary and HTML.")
    summary = None
    for record in records:
        raw = verified_artifact(client, bucket, record, 1024**2)
        if record["key"] == prefix + "summary.json":
            summary = decode_document(raw)
    require(isinstance(summary, dict) and summary.get("schema") == REPORT, "Invalid benchmark summary.")
    for field in ("intake_uid", "taskrun_uid", "provider_family", "model_digest", "selected_benchmarks", "state"):
        require(field in manifest and manifest[field] == summary.get(field), "Benchmark identity or scope mismatch.")
    rows = summary.get("rows")
    require(isinstance(rows, list) and len(rows) == len(scope), "Incomplete benchmark row set.")
    visible = [public_row(row, name) for row, name in zip(rows, scope)]
    statuses = [row["status"] for row in visible]
    if "evaluation_error" in statuses:
        require(len(scope) == 1, "A diagnostic publication must describe one selected benchmark.")
        state, label = "evaluation_error", "Evaluation error"
    elif any(row.get("benchmark_verdict") == "failed" or row.get("evaluation_verdict") == "failed"
             or row.get("failed_benchmarks") for row in visible):
        require(len(scope) == 1, "A failed verdict must describe a single intake selection.")
        state, label = "benchmark_failed", "Failed EvalHub verdict"
    elif "missing" in statuses:
        state, label = "evidence_gaps", "Missing result" if len(scope) == 1 else "Missing results"
    else:
        state, label = "complete", "Result available" if len(scope) == 1 else "Complete"
    require(summary["state"] == state, "Inconsistent benchmark report state.")
    details = None
    if "details" in manifest and with_details:
        details = public_details(client, bucket, prefix, manifest["details"], manifest, visible)
    return {"benchmarkDetails": details, "fileType": KIND, "title": "Garak benchmark results", "model": None, "passed": None,
            "benchmarkRows": visible, "meta": [
                {"label": "Report status", "value": label},
                {"label": "ModelCar digest", "value": digest},
                {"label": "Intake UID", "value": match["intake"]},
                {"label": "TaskRun UID", "value": match["task"]},
            ]}
