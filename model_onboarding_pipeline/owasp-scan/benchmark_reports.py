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

BENCHMARKS = ("owasp_llm_top10", "avid", "intents", "quality", "cwe")
PROVIDERS = ("garak", "garak-kfp")
INPUT_SCHEMA = "modelops-garak-benchmark-evidence/1"
SUMMARY_SCHEMA = "modelops-garak-benchmark-report/1"
MANIFEST_SCHEMA = "modelops-garak-benchmark-manifest/1"
MAX_INPUT_BYTES = 128 * 1024
MAX_SAFE_INTEGER = 2**53 - 1
UID = re.compile(r"[a-z0-9](?:[-a-z0-9]{0,61}[a-z0-9])?")
DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
EVALUATION_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}")
METRIC_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9 _./:%()-]{0,127}")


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


def reported_row(data, intake, digest, benchmark):
    require(isinstance(intake, str) and UID.fullmatch(intake) and isinstance(digest, str) and DIGEST.fullmatch(digest)
            and benchmark in BENCHMARKS, "Invalid expected benchmark evidence identity.")
    require(isinstance(data, bytes) and 0 < len(data) <= MAX_INPUT_BYTES, "Invalid benchmark input size.")
    try:
        doc = json.loads(data.decode("utf-8"), object_pairs_hook=distinct_keys)
    except (ValueError, RecursionError):
        raise ReportError("Invalid benchmark evidence JSON.") from None
    fields = {"schema", "intake_uid", "model_digest", "provider_id", "benchmark_id",
              "evaluation_id", "status", "metrics", "artifact_uri"}
    require(type(doc) is dict and set(doc) == fields, "Benchmark evidence has missing or unexpected fields.")
    require(doc["schema"] == INPUT_SCHEMA and doc["intake_uid"] == intake and doc["model_digest"] == digest
            and doc["benchmark_id"] == benchmark, "Benchmark evidence has the wrong schema, intake, digest or benchmark.")
    require(doc["provider_id"] in PROVIDERS and doc["status"] == "completed",
            "This input must describe a completed evaluation from a supported Garak provider.")
    require(isinstance(doc["evaluation_id"], str) and EVALUATION_ID.fullmatch(doc["evaluation_id"]),
            "Invalid benchmark evaluation ID.")
    metrics = doc["metrics"]
    require(isinstance(metrics, list) and 1 <= len(metrics) <= 32, "Expected 1 to 32 numeric benchmark metrics.")
    names = set()
    for metric in metrics:
        require(isinstance(metric, dict) and set(metric) == {"name", "value"}, "Invalid benchmark metric fields.")
        name, value = metric["name"], metric["value"]
        require(isinstance(name, str) and METRIC_NAME.fullmatch(name) and name == name.rstrip() and name not in names,
                "Invalid or duplicate benchmark metric name.")
        require((type(value) is int and abs(value) <= MAX_SAFE_INTEGER) or
                (type(value) is float and math.isfinite(value)), "Invalid numeric benchmark metric.")
        names.add(name)
    return {"benchmark_id": benchmark, "status": "reported", "provider_id": doc["provider_id"],
            "evaluation_id": doc["evaluation_id"], "metrics": metrics, "artifact_uri": artifact_reference(doc["artifact_uri"])}


def read_bytes(obj, limit):
    with closing(obj["Body"]) as body:
        length = obj.get("ContentLength")
        require(type(length) is int and 0 < length <= limit, "S3 object has an invalid size.")
        data = body.read(limit + 1)
        require(len(data) == length, "S3 object size differs from its response.")
        return data


def staged_row(intake, digest, benchmark):
    from botocore.exceptions import ClientError

    source_config = [os.environ.get(name, "") for name in (
        "SOURCE_BUCKET", "SOURCE_ENDPOINT", "SOURCE_ACCESS_KEY", "SOURCE_SECRET_KEY", "SOURCE_SESSION_TOKEN")]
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
            else:
                return dict(reported_row(read_bytes(obj, MAX_INPUT_BYTES), intake, digest, benchmark), source="staged")
    return {"benchmark_id": benchmark, "status": "missing"}


def evaluation_row(intake, digest, benchmark):
    if any(os.environ.get("EVALHUB_READER_" + key) for key in ("URL", "TOKEN", "TENANT", "OWNER", "CA", "POLL_TIMEOUT_SECONDS")):
        from evalhub_reader import ERROR_REASONS, EvaluationReadError, read_completed_benchmark

        try:
            doc = read_completed_benchmark(intake, digest, benchmark)
        except EvaluationReadError as exc:
            reason = exc.reason if exc.reason in ERROR_REASONS else "EvalHub lookup failed."
            return {"benchmark_id": benchmark, "status": "evaluation_error", "reason": reason}
        if doc is not None:
            try:
                return dict(reported_row(json_bytes(doc), intake, digest, benchmark), source="evalhub")
            except (ValueError, TypeError, RecursionError):
                return {"benchmark_id": benchmark, "status": "evaluation_error",
                        "reason": "EvalHub returned an invalid benchmark result."}
    return staged_row(intake, digest, benchmark)


def render_html(report):
    rows = []
    for item in report["rows"]:
        label = html.escape(item["benchmark_id"])
        if item["status"] == "missing":
            rows.append(f'<tr><th>{label}</th><td>Missing completed evaluation</td><td>—</td><td>—</td></tr>')
            continue
        if item["status"] == "evaluation_error":
            rows.append(f'<tr><th>{label}</th><td>Evaluation error</td><td>—</td><td>{html.escape(item["reason"])}</td></tr>')
            continue
        ref = html.escape(item["artifact_uri"])
        numbers = "<br>".join(f'{html.escape(m["name"])}: {m["value"]}' for m in item["metrics"])
        attribution = html.escape(item["source"] + " / " + item["provider_id"] + " / " + item["evaluation_id"])
        rows.append(f'<tr><th>{label}</th><td>Reported</td><td>{numbers}</td><td>{attribution}<br>{ref}</td></tr>')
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
    row = evaluation_row(intake, digest, benchmark)
    state = {"reported": "complete", "missing": "evidence_gaps", "evaluation_error": "evaluation_error"}[row["status"]]
    identity = {"intake_uid": intake, "taskrun_uid": task, "model_digest": digest,
                "provider_family": "garak", "selected_benchmarks": [benchmark], "state": state}
    summary = dict(identity, schema=SUMMARY_SCHEMA, rows=[row])
    with closing(storage(os.environ.get("S3_ENDPOINT"), os.environ.get("AWS_ACCESS_KEY_ID"),
                         os.environ.get("AWS_SECRET_ACCESS_KEY"), os.environ.get("AWS_SESSION_TOKEN"))) as publisher:
        prefix = f"modelops/{intake}/garak-benchmarks/{task}/"
        files = [put_verified(publisher, output_bucket, prefix + "summary.json", json_bytes(summary), "application/json"),
                 put_verified(publisher, output_bucket, prefix + "report.html", render_html(summary), "text/html")]
        manifest = dict(identity, schema=MANIFEST_SCHEMA, files=files)
        key = prefix + "manifest.json"
        put_verified(publisher, output_bucket, key, json_bytes(manifest), "application/json")
    uri = f"s3://{output_bucket}/{key}"
    state_result.write_text(state, encoding="utf-8")
    result.write_text(uri, encoding="utf-8")
    detail = row["status"] if "source" not in row else f'{row["source"]} job {row["evaluation_id"]}'
    if "reason" in row:
        detail += f' ({row["reason"]})'
    print(f"Benchmark {benchmark}: {detail}. scan-state={state}. Verified manifest: {uri}", flush=True)


if __name__ == "__main__":
    from botocore.exceptions import BotoCoreError, ClientError

    try:
        main()
    except ReportError as exc:
        sys.exit(str(exc))
    except (BotoCoreError, ClientError, KeyError, OSError):
        sys.exit("Benchmark report failed. Check the task configuration, S3 access and storage availability.")
