"""Publish the selected Garak evaluation and its verified S3 manifest."""

from contextlib import closing
import hashlib
import html
import json
import math
import os
from pathlib import Path
import re
import sys
from urllib.parse import urlsplit

BENCHMARKS = ("owasp_llm_top10", "avid", "avid_security", "avid_ethics", "avid_performance",
              "intents", "quality", "cwe", "quick")
PROVIDERS = ("garak", "garak-kfp")
INPUT_SCHEMA = "modelops-garak-benchmark-evidence/1"
INPUT_SCHEMA_V2 = "modelops-garak-benchmark-evidence/2"
SUMMARY_SCHEMA = "modelops-garak-benchmark-report/1"
MANIFEST_SCHEMA = "modelops-garak-benchmark-manifest/1"
DETAILS_SCHEMA = "modelops-garak-benchmark-details/1"
MAX_DETAILS_BYTES = 4 * 1024 * 1024
MAX_INPUT_BYTES = 128 * 1024
MAX_SAFE_INTEGER = 2**53 - 1
UID = re.compile(r"[a-z0-9](?:[-a-z0-9]{0,61}[a-z0-9])?")
DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
EVALUATION_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}")
METRIC_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9 _./:%()-]{0,127}")
COMPANION_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/|\-]{0,127}")
PROVIDER_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
SOURCE_MESSAGES = {
    "evalhub": {"unconfigured": "The EvalHub reader was not configured.",
                "no_match": "EvalHub returned no job for the intake tag and configured owner at lookup time."},
    "staged_s3": {"unconfigured": "The staged S3 input was not configured.",
                  "object_missing": "The configured S3 input bucket had no staged object for this intake and benchmark."},
}


class ReportError(ValueError):
    """Message safe to include in the Task log."""


def require(condition, message):
    if not condition:
        raise ReportError(message)


def selected_benchmark(benchmark_id, legacy_id=""):
    current, previous = benchmark_id.strip(), legacy_id.strip()
    require(not current or not previous or current == previous, "Conflicting benchmark ID parameters.")
    selected = current or previous
    require(selected in BENCHMARKS, "Select exactly one supported Garak benchmark ID.")
    return selected


def distinct_keys(pairs):
    values = {}
    for key, value in pairs:
        require(key not in values, "Duplicate field in benchmark evidence.")
        values[key] = value
    return values


def artifact_reference(value):
    error = "Invalid benchmark artifact reference."
    require(isinstance(value, str) and 0 < len(value) <= 2048, error)
    require(not any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in value)
            and not any(c in value for c in ("\\", "?", "#")), error)
    try:
        uri = urlsplit(value)
        require(uri.scheme in {"s3", "https"} and uri.hostname and uri.path not in ("", "/")
                and uri.username is None and uri.password is None, error)
        require(uri.port is None or uri.scheme == "https", error)
    except ValueError:
        raise ReportError(error) from None
    return value


def valid_number(value):
    return (type(value) is int and abs(value) <= MAX_SAFE_INTEGER) or (type(value) is float and math.isfinite(value))


def validate_metrics(metrics):
    require(isinstance(metrics, list) and 1 <= len(metrics) <= 32, "Expected 1 to 32 numeric benchmark metrics.")
    names = set()
    for metric in metrics:
        require(isinstance(metric, dict) and set(metric) == {"name", "value"}, "Invalid benchmark metric fields.")
        name, value = metric["name"], metric["value"]
        require(isinstance(name, str) and METRIC_NAME.fullmatch(name) and name == name.rstrip() and name not in names,
                "Invalid or duplicate benchmark metric name.")
        require(valid_number(value), "Invalid numeric benchmark metric.")
        names.add(name)


def reported_row(data, intake, digest, benchmark, *, live=False):
    require(isinstance(intake, str) and UID.fullmatch(intake) and isinstance(digest, str) and DIGEST.fullmatch(digest)
            and benchmark in BENCHMARKS, "Invalid expected benchmark evidence identity.")
    require(isinstance(data, bytes) and 0 < len(data) <= MAX_INPUT_BYTES, "Invalid benchmark input size.")
    try:
        doc = json.loads(data.decode("utf-8"), object_pairs_hook=distinct_keys)
    except (ValueError, RecursionError):
        raise ReportError("Invalid benchmark evidence JSON.") from None
    fields = {"schema", "intake_uid", "model_digest", "provider_id", "benchmark_id",
              "evaluation_id", "status", "metrics", "artifact_uri"}
    require(type(doc) is dict and doc.get("schema") in (INPUT_SCHEMA, INPUT_SCHEMA_V2), "Invalid benchmark evidence schema.")
    optional = set()
    if live or doc["schema"] == INPUT_SCHEMA_V2:
        optional = {"benchmark_verdict", "evaluation_verdict", "selected_criterion", "evaluation_criterion",
                    "companion_results", "failed_benchmarks"}
    require(fields <= doc.keys() <= fields | optional,
            "Benchmark evidence has missing or unexpected fields.")
    require(doc["intake_uid"] == intake and doc["model_digest"] == digest and doc["benchmark_id"] == benchmark,
            "Benchmark evidence has the wrong intake, digest or benchmark.")
    require(doc["provider_id"] in PROVIDERS and doc["status"] == "completed",
            "This input must describe a completed evaluation from a supported Garak provider.")
    require(isinstance(doc["evaluation_id"], str) and EVALUATION_ID.fullmatch(doc["evaluation_id"]),
            "Invalid benchmark evaluation ID.")
    validate_metrics(doc["metrics"])
    row = {"benchmark_id": benchmark, "status": "reported", "provider_id": doc["provider_id"],
           "evaluation_id": doc["evaluation_id"], "metrics": doc["metrics"],
           "artifact_uri": artifact_reference(doc["artifact_uri"])}
    for field in ("benchmark_verdict", "evaluation_verdict"):
        if field in doc:
            require(doc[field] in ("passed", "failed"), "Invalid EvalHub verdict.")
            row[field] = doc[field]
    for field, verdict in (("selected_criterion", "benchmark_verdict"), ("evaluation_criterion", "evaluation_verdict")):
        if field not in doc:
            continue
        criterion = doc[field]
        require(verdict in row and isinstance(criterion, dict) and valid_number(criterion.get("score"))
                and valid_number(criterion.get("threshold")), "Invalid scored criterion.")
        if field == "selected_criterion":
            name = criterion.get("metric")
            require({"score", "threshold", "metric"} <= criterion.keys() <= {"score", "threshold", "metric", "lower_is_better"}
                    and isinstance(name, str) and METRIC_NAME.fullmatch(name) and name == name.rstrip()
                    and ("lower_is_better" not in criterion or type(criterion["lower_is_better"]) is bool),
                    "Invalid selected benchmark criterion.")
        else:
            require(set(criterion) == {"score", "threshold"}, "Invalid evaluation criterion fields.")
        row[field] = criterion
    if "companion_results" in doc:
        companions = doc["companion_results"]
        require(isinstance(companions, list) and 1 <= len(companions) <= 32, "Invalid number of companion benchmarks.")
        seen = set()
        for item in companions:
            require(isinstance(item, dict) and set(item) == {"provider_id", "benchmark_id", "metrics"},
                    "Invalid companion benchmark fields.")
            provider, identifier = item["provider_id"], item["benchmark_id"]
            require(provider in ("lighteval", "guidellm") and isinstance(identifier, str)
                    and COMPANION_ID.fullmatch(identifier) and (provider, identifier) not in seen,
                    "Invalid or duplicate companion benchmark.")
            validate_metrics(item["metrics"])
            seen.add((provider, identifier))
        row["companion_results"] = companions
    if "failed_benchmarks" in doc:
        failures = doc["failed_benchmarks"]
        require(isinstance(failures, list) and 1 <= len(failures) <= 32, "Invalid number of failed benchmarks.")
        seen = set()
        for item in failures:
            require(isinstance(item, dict) and set(item) == {"provider_id", "benchmark_id"},
                    "Invalid failed benchmark fields.")
            provider, identifier = item["provider_id"], item["benchmark_id"]
            require(isinstance(provider, str) and PROVIDER_ID.fullmatch(provider) and isinstance(identifier, str)
                    and COMPANION_ID.fullmatch(identifier) and (provider, identifier) not in seen,
                    "Invalid or duplicate failed benchmark.")
            seen.add((provider, identifier))
        row["failed_benchmarks"] = failures
    return row


def read_bytes(obj, limit):
    with closing(obj["Body"]) as body:
        length = obj.get("ContentLength")
        require(type(length) is int and 0 < length <= limit, "S3 object has an invalid size.")
        data = body.read(limit + 1)
        require(len(data) == length, "S3 object size differs from its response.")
        return data


def staged_row(intake, digest, benchmark, evalhub_check):
    from botocore.exceptions import ClientError

    source_config = [os.environ.get(name, "") for name in (
        "SOURCE_BUCKET", "SOURCE_ENDPOINT", "SOURCE_ACCESS_KEY", "SOURCE_SECRET_KEY", "SOURCE_SESSION_TOKEN")]
    s3_check = "unconfigured"
    if any(source_config):
        bucket, endpoint, access, secret, token = source_config
        require(bucket, "Missing benchmark S3 source bucket.")
        key = f"modelops/{intake}/garak-benchmarks/input/{benchmark}.json"
        with closing(storage(endpoint, access, secret, token)) as source:
            try:
                obj = source.get_object(Bucket=bucket, Key=key)
            except ClientError as exc:
                if exc.response.get("Error", {}).get("Code") != "NoSuchKey":
                    raise ReportError(f"Cannot read the source for {benchmark}. Check the bucket and reader access.") from None
                s3_check = "object_missing"
            else:
                return dict(reported_row(read_bytes(obj, MAX_INPUT_BYTES), intake, digest, benchmark), source="staged")
    checks = {"evalhub": evalhub_check, "staged_s3": s3_check}
    reason = " ".join(SOURCE_MESSAGES[source][status] for source, status in checks.items())
    return {"benchmark_id": benchmark, "status": "missing", "source_checks": checks, "reason": reason}


def evaluation_row(intake, digest, benchmark, observation):
    evalhub_check = "unconfigured"
    if any(os.environ.get("EVALHUB_READER_" + key) for key in ("URL", "TOKEN", "TENANT", "OWNER", "CA", "POLL_TIMEOUT_SECONDS")):
        from evalhub_reader import ERROR_REASONS, EvaluationReadError, read_completed_benchmark

        try:
            doc = read_completed_benchmark(intake, digest, benchmark, observation=observation)
        except EvaluationReadError as exc:
            reason = exc.reason if exc.reason in ERROR_REASONS else "EvalHub lookup failed."
            return {"benchmark_id": benchmark, "status": "evaluation_error", "reason": reason}
        if doc is not None:
            try:
                return dict(reported_row(json_bytes(doc), intake, digest, benchmark, live=True), source="evalhub")
            except (ValueError, TypeError, RecursionError):
                return {"benchmark_id": benchmark, "status": "evaluation_error",
                        "reason": "EvalHub returned an invalid benchmark result."}
        evalhub_check = "no_match"
    return staged_row(intake, digest, benchmark, evalhub_check)


def metric_html(metrics):
    return "<br>".join(f'{html.escape(m["name"])}: {m["value"]}' for m in metrics)


def criterion_html(criterion):
    if criterion is None:
        return ""
    label = html.escape(criterion.get("metric", "Score"))
    detail = f'{label} {criterion["score"]}, threshold {criterion["threshold"]}'
    if "lower_is_better" in criterion:
        detail += ", lower is better" if criterion["lower_is_better"] else ", higher is better"
    return " (" + detail + ")"


def render_html(report):
    rows = []
    for item in report["rows"]:
        label = html.escape(item["benchmark_id"])
        if item["status"] == "missing":
            rows.append(f'<tr><th>{label}</th><td>Missing completed evaluation</td><td>—</td>'
                        f'<td>{html.escape(item.get("reason", ""))}</td></tr>')
            continue
        if item["status"] == "evaluation_error":
            rows.append(f'<tr><th>{label}</th><td>Evaluation error</td><td>—</td><td>{html.escape(item["reason"])}</td></tr>')
            continue
        ref = html.escape(item["artifact_uri"])
        numbers = metric_html(item["metrics"])
        attribution = html.escape(item["source"] + " / " + item["provider_id"] + " / " + item["evaluation_id"])
        verdict = html.escape(item.get("benchmark_verdict", "unavailable")) + criterion_html(item.get("selected_criterion"))
        job_verdict = html.escape(item.get("evaluation_verdict", "unavailable")) + criterion_html(item.get("evaluation_criterion"))
        rows.append(f'<tr><th>{label}</th><td>Completed<br>Benchmark verdict: {verdict}<br>'
                    f'Evaluation verdict: {job_verdict}</td><td>{numbers}</td><td>{attribution}<br>{ref}</td></tr>')
        for extra in item.get("companion_results", []):
            scope = "Capability" if extra["provider_id"] == "lighteval" else "Performance"
            rows.append(f'<tr><th>{html.escape(extra["benchmark_id"])}</th><td>{scope} measurement</td>'
                        f'<td>{metric_html(extra["metrics"])}</td><td>{html.escape(extra["provider_id"])} / '
                        f'{html.escape(item["evaluation_id"])}</td></tr>')
        if item.get("failed_benchmarks"):
            names = ", ".join(html.escape(f'{x["provider_id"]}/{x["benchmark_id"]}') for x in item["failed_benchmarks"])
            rows.append(f'<tr><th>Failed benchmark criteria</th><td colspan="3">{names}</td></tr>')
    return ('<!doctype html><html lang="en"><meta charset="utf-8"><title>Garak benchmark report</title>'
            '<h1>Garak benchmark report</h1><p>ModelCar ' + html.escape(report["model_digest"]) +
            '</p><table><thead><tr><th>Benchmark</th><th>Status</th><th>Metrics</th><th>Evaluation and source</th>'
            '</tr></thead><tbody>' + "".join(rows) + '</tbody></table></html>').encode()


def json_bytes(value):
    return (json.dumps(value, sort_keys=True, ensure_ascii=True, allow_nan=False) + "\n").encode()


def put_verified(client, bucket, key, data, content_type):
    from botocore.exceptions import ClientError

    # A retry may reuse identical artifacts but must never change a committed report.
    try:
        client.put_object(Bucket=bucket, Key=key, Body=data, ContentType=content_type, IfNoneMatch="*")
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") not in {"PreconditionFailed", "412"}:
            raise ReportError("S3 refused to publish a benchmark artifact.") from None
    stored = read_bytes(client.get_object(Bucket=bucket, Key=key), len(data))
    require(data == stored, "S3 readback differs from the intended benchmark artifact.")
    return {"key": key, "bytes": len(stored), "sha256": hashlib.sha256(stored).hexdigest()}


def endpoint_origin(url):
    try:
        parts = urlsplit(url)
        if (parts.scheme in ("http", "https") and parts.hostname and parts.username is None
                and parts.password is None and not parts.fragment):
            port = parts.port if parts.port is not None else (443 if parts.scheme == "https" else 80)
            return parts.scheme, parts.hostname, port
    except (ValueError, TypeError):
        pass
    raise ReportError("Invalid S3 endpoint.")


def storage(endpoint, access_key, secret_key, token):
    import boto3
    from botocore.config import Config

    require(access_key and secret_key, "Missing benchmark S3 credentials.")
    if endpoint:
        endpoint_origin(endpoint)
        require(not urlsplit(endpoint).query, "Invalid S3 endpoint.")
    client = boto3.client("s3", endpoint_url=endpoint or None, aws_access_key_id=access_key,
                          aws_secret_access_key=secret_key, aws_session_token=token or None,
                          config=Config(s3={"addressing_style": "path"}, signature_version="s3v4",
                                        ignore_configured_endpoint_urls=True, connect_timeout=5, read_timeout=20,
                                        retries={"total_max_attempts": 3}))
    origin = endpoint_origin(endpoint or client.meta.endpoint_url)

    def guard(request, **kwargs):
        require(endpoint_origin(request.url) == origin, "S3 attempted to redirect the benchmark credentials.")

    client.meta.events.register("before-send.s3", guard)
    return client


def main():
    result = Path(os.environ["REPORT_RESULT"])
    state_result = Path(os.environ["STATE_RESULT"])
    result.unlink(missing_ok=True)
    state_result.unlink(missing_ok=True)
    intake = os.environ["INTAKE_UID"]
    task = os.environ["TASK_UID"]
    digest = os.environ["MODEL_DIGEST"]
    require(UID.fullmatch(intake) and UID.fullmatch(task) and DIGEST.fullmatch(digest), "Invalid benchmark report identity.")
    benchmark = selected_benchmark(os.environ.get("BENCHMARK_ID", ""), os.environ.get("BENCHMARK_IDS", ""))
    output_bucket = os.environ["S3_BUCKET"]
    require(output_bucket, "Missing benchmark S3 output bucket.")
    print(f"Looking for completed Garak benchmark {benchmark} for intake {intake}.", flush=True)
    observation = {}
    row = evaluation_row(intake, digest, benchmark, observation)
    state = {"reported": "complete", "missing": "evidence_gaps", "evaluation_error": "evaluation_error"}[row["status"]]
    if row.get("failed_benchmarks") or "failed" in (row.get("benchmark_verdict"), row.get("evaluation_verdict")):
        state = "benchmark_failed"
    identity = {"intake_uid": intake, "taskrun_uid": task, "model_digest": digest,
                "provider_family": "garak", "selected_benchmarks": [benchmark], "state": state}
    summary = dict(identity, schema=SUMMARY_SCHEMA, rows=[row])
    with closing(storage(os.environ.get("S3_ENDPOINT"), os.environ.get("AWS_ACCESS_KEY_ID"),
                         os.environ.get("AWS_SECRET_ACCESS_KEY"), os.environ.get("AWS_SESSION_TOKEN"))) as publisher:
        prefix = f"modelops/{intake}/garak-benchmarks/{task}/"
        if observation:
            from garak_logs import archive_logs

            try:
                logs = archive_logs(publisher, output_bucket, prefix, observation["evaluation_id"],
                                    benchmark, observation["provider_id"], observation.get("benchmark_index"))
            except RuntimeError as exc:
                raise ReportError("Benchmark logs could not be published and verified in S3.") from exc
            if observation["state"] in ("pending", "running"):
                if logs["status"] == "complete":
                    logs["status"] = "partial"
                logs["issues"].append({"reason": "job_still_running"})
        else:
            logs = {"status": "unavailable", "streams": [], "issues": [{"reason": "no_verified_live_job"}]}
        details = {"schema": DETAILS_SCHEMA, "intake_uid": intake, "taskrun_uid": task, "model_digest": digest,
                   "benchmark_id": benchmark, "evaluation": observation or None, "logs": logs}
        encoded = json_bytes(details)
        require(len(encoded) <= MAX_DETAILS_BYTES, "Benchmark detail index exceeds the supported report size.")
        detail_file = put_verified(publisher, output_bucket, prefix + "details.json", encoded, "application/json")
        files = [put_verified(publisher, output_bucket, prefix + "summary.json", json_bytes(summary), "application/json"),
                 put_verified(publisher, output_bucket, prefix + "report.html", render_html(summary), "text/html")]
        manifest = dict(identity, schema=MANIFEST_SCHEMA, files=files, details=detail_file)
        key = prefix + "manifest.json"
        put_verified(publisher, output_bucket, key, json_bytes(manifest), "application/json")
    uri = f"s3://{output_bucket}/{key}"
    state_result.write_text(state, encoding="utf-8")
    result.write_text(uri, encoding="utf-8")
    detail = row["status"] if "source" not in row else f'{row["source"]} job {row["evaluation_id"]}'
    for field in ("benchmark_verdict", "evaluation_verdict"):
        if field in row:
            detail += f' {field}={row[field]}'
    if row.get("failed_benchmarks"):
        detail += " failed criteria: " + ", ".join(f'{x["provider_id"]}/{x["benchmark_id"]}' for x in row["failed_benchmarks"])
    if "reason" in row:
        detail += f' ({row["reason"]})'
    print(f"Log archive: {logs['status']}, {len(logs['streams'])} streams, {len(logs['issues'])} issues.", flush=True)
    print(f"Benchmark {benchmark}: {detail}. scan-state={state}. Verified manifest: {uri}", flush=True)


if __name__ == "__main__":
    from botocore.exceptions import BotoCoreError, ClientError

    try:
        main()
    except ReportError as exc:
        sys.exit(str(exc))
    except (BotoCoreError, ClientError, KeyError, OSError):
        sys.exit("Benchmark report failed. Check the task configuration, S3 access and storage availability.")
