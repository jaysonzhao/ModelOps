"""Verify and render public summaries from completed Garak benchmark publications."""

from contextlib import closing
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


def public_metrics(metrics):
    require(isinstance(metrics, list) and 1 <= len(metrics) <= 32, "A reported benchmark needs metrics.")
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


def committed_summary(client, bucket, key, match):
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
        size = record.get("bytes")
        require(type(size) is int and 0 < size <= 1024**2, "Invalid benchmark artifact size.")
        raw = read_object(client, bucket, record["key"], size)
        require(len(raw) == size and hashlib.sha256(raw).hexdigest() == record.get("sha256"),
                "Benchmark artifact differs from the manifest.")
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
    return {"fileType": KIND, "title": "Garak benchmark results", "model": None, "passed": None,
            "benchmarkRows": visible, "meta": [
                {"label": "Report status", "value": label},
                {"label": "ModelCar digest", "value": digest},
                {"label": "Intake UID", "value": match["intake"]},
                {"label": "TaskRun UID", "value": match["task"]},
            ]}
