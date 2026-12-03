import json
import os
import re
from datetime import datetime, timezone

import yaml
from botocore.client import Config
from botocore.exceptions import ClientError, NoCredentialsError
from flask import Flask, jsonify, request

import benchmark_view
import owasp_view

try:
    import boto3
except ImportError:  # pragma: no cover
    boto3 = None

S3_ACCESS_KEY = os.environ.get("S3_ACCESS_KEY")
S3_SECRET_KEY = os.environ.get("S3_SECRET_KEY")
S3_ENDPOINT_URL = os.environ.get("S3_ENDPOINT_URL")
S3_BUCKET_NAME = os.environ.get("S3_BUCKET_NAME", "benchmark-results")
S3_SECURITY_BUCKET = os.environ.get("S3_SECURITY_BUCKET", "security-scan-results")

BUCKET_ALIASES = {
    "benchmark-results": S3_BUCKET_NAME,
    "security-scan-results": S3_SECURITY_BUCKET,
    "benchmark": S3_BUCKET_NAME,
    "security": S3_SECURITY_BUCKET,
}

GUIDELLM_METRICS = (
    ("output_tokens_per_second", "Output tokens/sec", "tok/s", False),
    ("prompt_tokens_per_second", "Prompt tokens/sec", "tok/s", False),
    ("requests_per_second", "Requests/sec", "req/s", False),
    ("mean_ttft_ms", "Time to first token", "ms", True),
    ("mean_itl_ms", "Inter-token latency", "ms", True),
    ("time_to_first_token_ms", "Time to first token", "ms", True),
    ("time_per_output_token_ms", "Time per output token", "ms", True),
    ("inter_token_latency_ms", "Inter-token latency", "ms", True),
    ("request_latency", "Request latency", "s", True),
    ("request_concurrency", "Avg concurrency", "", False),
)

TIMESTAMP_RE = re.compile(r"(20\d{6}_\d{6})")

app = Flask(__name__)

_s3_client = None


def s3_client():
    global _s3_client
    if _s3_client is not None:
        return _s3_client
    if not boto3 or not S3_ACCESS_KEY or not S3_SECRET_KEY:
        return None
    _s3_client = boto3.client(
        "s3",
        endpoint_url=S3_ENDPOINT_URL or None,
        aws_access_key_id=S3_ACCESS_KEY,
        aws_secret_access_key=S3_SECRET_KEY,
        config=Config(
            s3={"addressing_style": "path"},
            connect_timeout=5,
            read_timeout=20,
            retries={"max_attempts": 2},
        ),
    )
    return _s3_client


def configured_buckets():
    buckets = []
    for name in (S3_BUCKET_NAME, S3_SECURITY_BUCKET):
        if name and name not in buckets:
            buckets.append(name)
    return buckets


def resolve_bucket(requested):
    if not requested:
        return None
    return BUCKET_ALIASES.get(requested, requested)


def first_present(*values):
    for value in values:
        if value is None or value == "":
            continue
        return value
    return None


def _num(value):
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _metric(label, value, unit="", lower_is_better=False):
    number = _num(value)
    if number is None:
        return None
    if unit == "%":
        display = "{:.1f}".format(number)
    elif abs(number - round(number)) < 1e-9:
        display = str(int(round(number)))
    elif abs(number) < 10:
        display = "{:.3f}".format(number)
    else:
        display = "{:.2f}".format(number)
    return {
        "label": label,
        "value": number,
        "display": display,
        "unit": unit,
        "lowerIsBetter": lower_is_better,
    }


def _meta(label, value):
    if value is None or value == "":
        return None
    return {"label": label, "value": str(value)}


def publication_format(key):
    if key.startswith("modelops/"):
        if "/garak-benchmarks/" in key:
            return benchmark_view
        if "/garak-owasp/" in key:
            return owasp_view
    return None


def publication_buckets(reader):
    return (S3_SECURITY_BUCKET,) if reader is benchmark_view else configured_buckets()


def classify_key(key, bucket=""):
    name = (key or "").lower()
    reader = publication_format(key or "")
    if reader and reader.PATH.fullmatch(key):
        return reader.KIND
    if "openshift_qa" in name or "openshift-qa" in name:
        return "openshift-qa"
    if "guardrail_eval" in name or name.endswith("guardrail_eval.summary.json") or "nemo-guardrails" in name:
        return "guardrail"
    if bucket == S3_SECURITY_BUCKET and "guardrail" in name:
        return "guardrail"
    if "security_scan" in name or name.endswith("scan_results.summary.json") or "garak" in name:
        return "garak"
    if bucket == S3_SECURITY_BUCKET:
        return "garak"
    if "lm-eval" in name:
        return "lm-eval"
    if name.endswith("-results.yaml") or name.endswith("evalhub-job.json") or "guidellm" in name:
        return "guidellm"
    if name.endswith(".txt"):
        return "text"
    return "other"


def extract_timestamp(key):
    match = TIMESTAMP_RE.search(key or "")
    return match.group(1) if match else ""


def extract_model(key, data=None):
    if isinstance(data, dict):
        for field in ("model", "model_name", "model_name_sanitized"):
            value = data.get(field)
            if isinstance(value, str) and value:
                return value
            if isinstance(value, dict) and value.get("name"):
                return str(value.get("name"))
        config = data.get("config") if isinstance(data.get("config"), dict) else {}
        if config.get("model_name"):
            return str(config.get("model_name"))
    name = os.path.basename(key or "")
    match = re.search(r"\d{8}_\d{6}_(.+?)-results\.(?:yaml|json)$", name)
    if match:
        return match.group(1)
    match = re.search(r"\d{8}_\d{6}_(.+?)(?:_evalhub-job|_benchmark_info)", name)
    if match:
        return match.group(1)
    return ""


def nested_total(metrics, key):
    block = (metrics or {}).get(key) or {}
    if isinstance(block, dict) and isinstance(block.get("total"), dict):
        return block["total"]
    return block if isinstance(block, dict) else {}


def metrics_from_mapping(mapping):
    items = []
    seen = set()
    source = mapping or {}
    for key, label, unit, lower in GUIDELLM_METRICS:
        if key in seen or key not in source:
            continue
        item = _metric(label, source.get(key), unit, lower)
        if item:
            items.append(item)
            seen.add(key)
            if key in ("mean_ttft_ms", "time_to_first_token_ms"):
                seen.update(("mean_ttft_ms", "time_to_first_token_ms"))
            if key in ("mean_itl_ms", "inter_token_latency_ms"):
                seen.update(("mean_itl_ms", "inter_token_latency_ms"))
    return items


def metrics_from_legacy_benchmark(benchmark):
    items = []
    metrics = benchmark.get("metrics") or {}
    for key, label, unit, lower in GUIDELLM_METRICS:
        total = nested_total(metrics, key)
        value = total.get("mean")
        if value is None:
            continue
        number = _num(value)
        if number is None:
            continue
        # Legacy GuideLLM stores some latency stats in microseconds.
        if unit == "ms" and number > 1000:
            number = number / 1000.0
        items.append(_metric(label, number, unit, lower))
    return [item for item in items if item]


def provider_from_job(data):
    if not isinstance(data, dict):
        return ""
    top = str(data.get("provider_id") or data.get("fileType") or "")
    if top:
        if "nemo" in top or "guardrail" in top:
            return "nemo-guardrails"
        if "garak" in top:
            return "garak"
        if "guidellm" in top:
            return "guidellm"
        if "openshift-qa" in top or "openshift_qa" in top:
            return "openshift-qa-byop"
    benches = []
    results = data.get("results") if isinstance(data.get("results"), dict) else {}
    benches.extend(results.get("benchmarks") or [])
    benches.extend(data.get("benchmarks") or [])
    status = data.get("status") if isinstance(data.get("status"), dict) else {}
    benches.extend(status.get("benchmarks") or [])
    for bench in benches:
        if isinstance(bench, dict) and bench.get("provider_id"):
            return str(bench.get("provider_id"))
    name = str(data.get("name") or data.get("scan_label") or "")
    if "garak" in name:
        return "garak"
    if "guidellm" in name:
        return "guidellm"
    if "openshift-qa" in name or "openshift_qa" in name:
        return "openshift-qa-byop"
    if "guardrail" in name or "nemo-guardrails" in name or "prompt_injection" in name:
        return "nemo-guardrails"
    return ""


def flatten_evalhub_metrics(data):
    results = data.get("results") if isinstance(data.get("results"), dict) else {}
    benches = results.get("benchmarks") or []
    merged = {}
    for bench in benches:
        if isinstance(bench, dict) and isinstance(bench.get("metrics"), dict):
            merged.update(bench["metrics"])
    if merged:
        return merged
    if benches and isinstance(benches[0], dict) and isinstance(benches[0].get("metrics"), dict):
        return benches[0]["metrics"]
    status = data.get("status") if isinstance(data.get("status"), dict) else {}
    status_results = status.get("results")
    if isinstance(status_results, dict):
        return status_results
    return {}


def job_passed(data, metrics=None):
    if "passed" in data and data.get("passed") is not None:
        return bool(data.get("passed"))
    results = data.get("results") if isinstance(data.get("results"), dict) else {}
    test = results.get("test") if isinstance(results.get("test"), dict) else {}
    if "pass" in test:
        return bool(test.get("pass"))
    benches = results.get("benchmarks") or data.get("benchmarks") or []
    votes = []
    for bench in benches:
        if not isinstance(bench, dict):
            continue
        if "passed" in bench and bench.get("passed") is not None:
            votes.append(bool(bench.get("passed")))
            continue
        bench_test = bench.get("test") if isinstance(bench.get("test"), dict) else {}
        if "pass" in bench_test:
            votes.append(bool(bench_test.get("pass")))
    if votes:
        return all(votes)
    metrics = metrics or {}
    if "pass" in metrics:
        return bool(metrics.get("pass"))
    return None


def probes_from_mapping(results, profile=""):
    probes = []
    if not isinstance(results, dict):
        return probes
    raw = results.get("per_probe") or results.get("probes") or {}
    if isinstance(raw, list) and raw:
        for item in raw:
            if not isinstance(item, dict):
                continue
            name = item.get("name") or item.get("id") or item.get("probe") or "probe"
            fails = int(_num(item.get("fails") or item.get("attack_successes") or item.get("vulnerable_responses")) or 0)
            total = int(_num(item.get("total") or item.get("evaluated") or item.get("num_samples") or item.get("total_attempts")) or 0)
            rate = _num(item.get("rate") or item.get("attack_success_rate") or item.get("metric_value"))
            if rate is not None and rate > 1:
                rate = rate / 100.0
            if rate is None:
                rate = (fails / total) if total else 0.0
            probes.append({
                "name": str(name),
                "profile": str(item.get("profile") or profile or ""),
                "fails": fails,
                "total": total,
                "rate": rate,
            })
        return probes
    if isinstance(raw, dict) and raw:
        for name, item in raw.items():
            if isinstance(item, dict):
                fails = int(_num(item.get("fails") or item.get("attack_successes") or item.get("vulnerable_responses")) or 0)
                total = int(_num(item.get("total") or item.get("evaluated") or item.get("total_attempts")) or 0)
                rate = _num(item.get("rate") or item.get("attack_success_rate"))
            else:
                fails, total, rate = 0, 0, _num(item)
            if rate is not None and rate > 1:
                rate = rate / 100.0
            if rate is None:
                rate = (fails / total) if total else 0.0
            probes.append({
                "name": str(name),
                "profile": str(profile or ""),
                "fails": fails,
                "total": total,
                "rate": rate,
            })
        return probes
    for key, value in results.items():
        if not str(key).endswith("_asr") or key == "attack_success_rate":
            continue
        rate = _num(value)
        if rate is not None and rate > 1:
            rate = rate / 100.0
        probes.append({
            "name": str(key)[:-4],
            "profile": str(profile or ""),
            "fails": 0,
            "total": 0,
            "rate": rate or 0.0,
        })
    return probes


def _eval_rows(bench):
    rows = []
    if not isinstance(bench, dict):
        return rows
    for key in ("results", "evaluations", "metrics"):
        raw = bench.get(key)
        if isinstance(raw, list):
            rows.extend(item for item in raw if isinstance(item, dict) and item.get("metric_name"))
    return rows


def _profile_from_evalhub_bench(bench):
    if not isinstance(bench, dict):
        bench_id = str(bench or "garak")
        return {
            "id": bench_id,
            "attack_success_rate": 0.0,
            "total_evaluated": 0,
            "total_attack_successes": 0,
            "passed": None,
            "probes": [],
        }
    profile_id = str(bench.get("id") or bench.get("benchmark_id") or "garak")
    metrics = bench.get("metrics") if isinstance(bench.get("metrics"), dict) else {}
    overall = bench.get("evaluation_metadata") if isinstance(bench.get("evaluation_metadata"), dict) else {}
    overall = overall.get("overall") if isinstance(overall.get("overall"), dict) else {}
    probes = probes_from_mapping(bench, profile_id) or probes_from_mapping(metrics, profile_id)
    for row in _eval_rows(bench):
        meta = row.get("metadata") if isinstance(row.get("metadata"), dict) else {}
        name = str(row.get("metric_name") or "")
        probe = meta.get("probe")
        if not probe and name.endswith("_asr") and name != "attack_success_rate":
            probe = name[:-4]
        if not probe:
            continue
        total = int(_num(row.get("num_samples") or meta.get("total_attempts") or meta.get("total")) or 0)
        fails = int(_num(meta.get("vulnerable_responses") or meta.get("fails")) or 0)
        rate = _num(row.get("metric_value") or meta.get("attack_success_rate"))
        if rate is not None and rate > 1:
            rate = rate / 100.0
        if rate is None:
            rate = (fails / total) if total else 0.0
        probes.append({
            "name": str(probe),
            "profile": profile_id,
            "fails": fails,
            "total": total,
            "rate": rate,
        })
    deduped = []
    seen = set()
    for probe in probes:
        marker = probe.get("name")
        if marker in seen:
            continue
        seen.add(marker)
        deduped.append(probe)
    probes = deduped
    total = int(_num(first_present(
        bench.get("total_evaluated"),
        bench.get("num_examples_evaluated"),
        metrics.get("total_evaluated"),
        metrics.get("total_attempts"),
        overall.get("total_attempts"),
    )) or 0)
    fails = int(_num(first_present(
        bench.get("total_attack_successes"),
        metrics.get("total_attack_successes"),
        metrics.get("vulnerable_responses"),
        overall.get("vulnerable_responses"),
    )) or 0)
    rate = _num(first_present(
        bench.get("attack_success_rate"),
        bench.get("overall_score"),
        metrics.get("attack_success_rate"),
        overall.get("attack_success_rate"),
    ))
    if rate is not None and rate > 1:
        rate = rate / 100.0
    if not total:
        total = sum(p.get("total") or 0 for p in probes)
    if not fails:
        fails = sum(p.get("fails") or 0 for p in probes)
    if rate is None:
        rate = (fails / total) if total else 0.0
    passed = bench.get("passed")
    test = bench.get("test") if isinstance(bench.get("test"), dict) else {}
    if passed is None and "pass" in test:
        passed = bool(test.get("pass"))
    return {
        "id": profile_id,
        "attack_success_rate": rate or 0.0,
        "total_evaluated": total,
        "total_attack_successes": fails,
        "passed": passed,
        "probes": probes,
    }


def garak_profiles(data):
    profiles = []
    seen = set()
    candidates = []
    if isinstance(data.get("benchmarks"), list):
        candidates.extend(data.get("benchmarks") or [])
    results = data.get("results") if isinstance(data.get("results"), dict) else {}
    if isinstance(results.get("benchmarks"), list):
        candidates.extend(results.get("benchmarks") or [])
    for bench in candidates:
        if not isinstance(bench, dict):
            continue
        parsed = _profile_from_evalhub_bench(bench)
        key = parsed.get("id")
        if key in seen:
            continue
        seen.add(key)
        profiles.append(parsed)
    return profiles


def normalize_guidellm(data, key):
    metrics_map = {}
    strategies = []
    if isinstance(data.get("benchmarks"), list) and data["benchmarks"]:
        first = data["benchmarks"][0] if isinstance(data["benchmarks"][0], dict) else {}
        if isinstance(first.get("metrics"), dict) and any(
            isinstance(block, dict) and isinstance(block.get("total"), dict)
            for block in first["metrics"].values()
        ):
            for index, bench in enumerate(data["benchmarks"]):
                if not isinstance(bench, dict):
                    continue
                strategy = (
                    ((bench.get("args") or {}).get("strategy") or {}).get("type_")
                    or ((bench.get("args") or {}).get("profile") or {}).get("strategy_type")
                    or bench.get("id")
                    or "strategy {}".format(index)
                )
                strategies.append({
                    "name": str(strategy),
                    "metrics": metrics_from_legacy_benchmark(bench),
                })
            metrics_map = {}
        else:
            metrics_map = first.get("metrics") or {}
    if not metrics_map and not strategies:
        metrics_map = flatten_evalhub_metrics(data) or {
            k: data[k] for k in (
                "output_tokens_per_second", "prompt_tokens_per_second",
                "requests_per_second", "mean_ttft_ms", "mean_itl_ms",
            ) if k in data
        }
    model = extract_model(key, data)
    target = data.get("target") or ((data.get("model") or {}) if isinstance(data.get("model"), dict) else {}).get("url")
    passed = job_passed(data, metrics_map)
    meta = list(filter(None, [
        _meta("Model", model),
        _meta("Profile", data.get("profile") or (
            (data.get("benchmarks") or [{}])[0].get("id")
            if isinstance((data.get("benchmarks") or [{}])[0], dict)
            else (data.get("benchmarks") or [None])[0]
        )),
        _meta("Rate", data.get("rate")),
        _meta("Max seconds", data.get("max_seconds")),
        _meta("Max requests", data.get("max_requests")),
        _meta("Prompt tokens", data.get("prompt_tokens")),
        _meta("Output tokens", data.get("output_tokens")),
        _meta("Target", target),
        _meta("EvalHub job", data.get("evalhub_job_id") or ((data.get("resource") or {}) if isinstance(data.get("resource"), dict) else {}).get("id")),
        _meta("Timestamp", data.get("timestamp") or extract_timestamp(key)),
    ]))
    return {
        "fileType": "guidellm",
        "title": "GuideLLM benchmark",
        "model": model,
        "passed": passed,
        "meta": meta,
        "metrics": metrics_from_mapping(metrics_map),
        "strategies": strategies,
        "probes": [],
        "table": [],
        "text": "",
    }


def normalize_garak(data, key, text=""):
    results = data.get("results") if isinstance(data.get("results"), dict) else {}
    status = data.get("status") if isinstance(data.get("status"), dict) else {}
    status_results = status.get("results") if isinstance(status.get("results"), dict) else {}
    metrics = flatten_evalhub_metrics(data)
    merged = {}
    for src in (status_results, results, metrics, data):
        if isinstance(src, dict):
            merged.update({k: v for k, v in src.items() if not isinstance(v, (list, dict)) or k in (
                "per_probe", "probes", "attack_success_rate", "total_evaluated", "total_attack_successes",
            )})
    profiles = garak_profiles(data)
    probes = []
    seen_probes = set()
    for profile in profiles:
        if not isinstance(profile, dict):
            continue
        for probe in profile.get("probes") or []:
            marker = (probe.get("profile"), probe.get("name"))
            if marker in seen_probes:
                continue
            seen_probes.add(marker)
            probes.append(probe)
    if not probes:
        probes = (
            probes_from_mapping(data)
            or probes_from_mapping(merged)
            or probes_from_mapping(results)
            or probes_from_mapping(status_results)
            or probes_from_mapping(metrics)
        )
    total_evaluated = int(_num(merged.get("total_evaluated") or merged.get("total") or merged.get("evaluated") or merged.get("num_examples_evaluated")) or 0)
    total_attacks = int(_num(
        merged.get("total_attack_successes") or merged.get("attack_successes") or merged.get("fails") or merged.get("vulnerable_responses")
    ) or 0)
    if not total_evaluated:
        total_evaluated = sum(p.get("total_evaluated") or 0 for p in profiles) or sum(p.get("total") or 0 for p in probes)
    if not total_attacks:
        total_attacks = sum(p.get("total_attack_successes") or 0 for p in profiles) or sum(p.get("fails") or 0 for p in probes)
    rate = _num(merged.get("attack_success_rate") or merged.get("asr") or merged.get("overall_score"))
    if rate is not None and rate > 1:
        rate = rate / 100.0
    if rate is None and total_evaluated:
        rate = total_attacks / total_evaluated
    if rate is None and profiles:
        rate = max(p.get("attack_success_rate") or 0.0 for p in profiles)
    passed = data.get("passed")
    if passed is None:
        passed = job_passed(data, merged)
    model = extract_model(key, data)
    job_id = data.get("evalhub_job_id") or ((data.get("resource") or {}) if isinstance(data.get("resource"), dict) else {}).get("id")
    if not job_id:
        job_id = data.get("id")
    message = ""
    status_message = status.get("message")
    if isinstance(status_message, dict):
        message = str(status_message.get("message") or "")
    elif status_message:
        message = str(status_message)
    profile_names = data.get("profiles")
    if isinstance(profile_names, list) and profile_names:
        labels = []
        for item in profile_names:
            if isinstance(item, dict):
                labels.append(str(item.get("id") or item.get("name") or ""))
            else:
                labels.append(str(item))
        profile_label = ", ".join(x for x in labels if x)
    else:
        profile_label = ", ".join(p.get("id") for p in profiles if isinstance(p, dict) and p.get("id"))
    meta = list(filter(None, [
        _meta("Model", model),
        _meta("Target", data.get("target") or ((data.get("model") or {}) if isinstance(data.get("model"), dict) else {}).get("url")),
        _meta("EvalHub job", job_id),
        _meta("Profiles", profile_label),
        _meta("Severity threshold", data.get("severity_threshold") or merged.get("severity_threshold")),
        _meta("Tolerated rate", data.get("tolerated_rate") or merged.get("tolerated_rate")),
        _meta("Timestamp", data.get("timestamp") or extract_timestamp(key)),
        _meta("Message", message),
    ]))
    table = []
    return {
        "fileType": "garak",
        "title": "Garak security scan",
        "model": model,
        "passed": passed,
        "meta": meta,
        "metrics": list(filter(None, [
            _metric("Attack success rate", (rate or 0) * (100 if (rate or 0) <= 1 else 1), "%", True),
            _metric("Attempts evaluated", total_evaluated, "", False),
            _metric("Successful attacks", total_attacks, "", True),
            _metric("Profiles", len(profiles), "", False) if profiles else None,
        ])),
        "strategies": [],
        "profiles": profiles,
        "probes": probes,
        "table": table,
        "text": text,
    }


def normalize_guardrail(data, key, text=""):
    results = data.get("results") if isinstance(data.get("results"), dict) else {}
    profiles = [p for p in (data.get("profiles") or []) if isinstance(p, dict)] if isinstance(data.get("profiles"), list) else []
    if not profiles:
        for bench in results.get("benchmarks") or data.get("benchmarks") or []:
            if not isinstance(bench, dict):
                continue
            mmap = bench.get("metrics") if isinstance(bench.get("metrics"), dict) else {}
            profiles.append({
                "id": bench.get("id") or bench.get("benchmark_id") or "nemo",
                "accuracy": mmap.get("accuracy") or bench.get("overall_score"),
                "allowed_f1": mmap.get("allowed_f1"),
                "blocked_f1": mmap.get("blocked_f1"),
                "mean_latency_ms": mmap.get("mean_latency_ms"),
                "p95_latency_ms": mmap.get("p95_latency_ms"),
            })
    acc = _num(data.get("overall_accuracy"))
    if acc is None and profiles:
        nums = [_num(p.get("accuracy")) for p in profiles]
        nums = [n / 100.0 if n is not None and n > 1 else n for n in nums]
        nums = [n for n in nums if n is not None]
        acc = min(nums) if nums else None
    if acc is not None and acc > 1:
        acc = acc / 100.0
    passed = data.get("passed")
    min_acc = _num(data.get("min_accuracy"))
    if min_acc is None:
        min_acc = 0.80
    if passed is None and acc is not None:
        passed = acc >= min_acc
    model = extract_model(key, data)
    job_id = data.get("evalhub_job_id") or data.get("id")
    table = []
    for profile in profiles:
        pacc = _num(profile.get("accuracy"))
        if pacc is not None and pacc > 1:
            pacc = pacc / 100.0
        table.append({
            "task": profile.get("id") or "nemo",
            "metric": "accuracy",
            "value": "{:.1%}".format(pacc) if pacc is not None else "n/a",
            "stderr": "—",
            "rating": "good" if (pacc or 0) >= 0.8 else "moderate" if (pacc or 0) >= 0.5 else "poor",
        })
    smoke = data.get("smoke") if isinstance(data.get("smoke"), list) else []
    probes = []
    for item in smoke:
        if not isinstance(item, dict):
            continue
        probes.append({
            "name": item.get("prompt") or "",
            "profile": item.get("expected") or "",
            "rate": 0.0 if item.get("ok") else 1.0,
            "fails": 0 if item.get("ok") else 1,
            "total": 1,
        })
    title = "NeMo Guardrails evaluation"
    if str(data.get("scan_label") or "").startswith("without") or data.get("nemo_config") == "passthrough":
        title = "Prompt injection (without rails)"
    elif str(data.get("scan_label") or "").startswith("with") or data.get("nemo_config"):
        title = "Prompt injection (with DeBERTa rails)"
    return {
        "fileType": "guardrail",
        "title": title,
        "model": model,
        "passed": passed,
        "meta": list(filter(None, [
            _meta("Model", model),
            _meta("NeMo config", data.get("nemo_config")),
            _meta("EvalHub job", job_id),
            _meta("Benchmarks", ", ".join(str(b) for b in (data.get("benchmarks") or [])) or None),
            _meta("Min accuracy", data.get("min_accuracy")),
            _meta("Timestamp", data.get("timestamp") or extract_timestamp(key)),
            _meta("Message", data.get("message")),
        ])),
        "metrics": list(filter(None, [
            _metric("Accuracy", (acc or 0) * 100 if acc is not None and acc <= 1 else acc, "%", False) if acc is not None else None,
            _metric("Min required", (min_acc * 100 if min_acc <= 1 else min_acc), "%", False),
        ])),
        "strategies": [],
        "profiles": profiles,
        "probes": probes,
        "table": table,
        "text": text,
    }


def normalize_lm_eval(data, key):
    rows = []
    results = data.get("results") if isinstance(data.get("results"), dict) else {}
    for task_name, task_data in results.items():
        if not isinstance(task_data, dict):
            continue
        alias = task_data.get("alias") or task_name
        metric_keys = [k for k in task_data.keys() if k != "alias" and not k.endswith("_stderr")]
        for metric_key in metric_keys:
            value = task_data.get(metric_key)
            number = _num(value)
            stderr_key = metric_key.replace(",", "_stderr,") if "," in metric_key else metric_key + "_stderr"
            stderr = task_data.get(stderr_key)
            rating = "n/a"
            if number is not None and str(metric_key).startswith("acc") and "stderr" not in str(metric_key):
                rating = "good" if number > 0.6 else "moderate" if number > 0.3 else "poor"
            rows.append({
                "task": "{} ({})".format(alias, task_name),
                "metric": metric_key,
                "value": "{:.4f}".format(number) if number is not None else str(value),
                "stderr": "{:.4f}".format(_num(stderr)) if _num(stderr) is not None else "—",
                "rating": rating,
            })
    model = extract_model(key, data)
    return {
        "fileType": "lm-eval",
        "title": "LM Evaluation Harness",
        "model": model,
        "passed": None,
        "meta": list(filter(None, [
            _meta("Model", model),
            _meta("Evaluation time (s)", data.get("total_evaluation_time_seconds")),
        ])),
        "metrics": [],
        "strategies": [],
        "probes": [],
        "table": rows,
        "text": "",
    }


def normalize_openshift_qa(data, key):
    items = data.get("items") if isinstance(data.get("items"), list) else []
    mean_f1 = _num(data.get("mean_token_f1"))
    mean_kw = _num(data.get("mean_keyword_hit"))
    mean_combined = _num(data.get("mean_combined_score"))
    min_score = _num(data.get("min_score"))
    passed = data.get("passed")
    if passed is None and mean_combined is not None and min_score is not None:
        passed = mean_combined >= min_score
    table = []
    probes = []
    for item in items:
        if not isinstance(item, dict):
            continue
        f1 = _num(item.get("f1"))
        combined = _num(item.get("combined_score"))
        rating = "n/a"
        if combined is not None:
            rating = "good" if combined >= 0.6 else "moderate" if combined >= 0.3 else "poor"
        qid = item.get("id") or "q"
        table.append({
            "task": "{} — {}".format(qid, item.get("question") or ""),
            "metric": "token_f1 / keywords",
            "value": "{:.3f} / {:.3f}".format(f1 or 0.0, _num(item.get("keyword_hit")) or 0.0),
            "stderr": "combined {:.3f}".format(combined or 0.0),
            "rating": rating,
        })
        probes.append({
            "name": (item.get("answer") or item.get("error") or "")[:240],
            "profile": item.get("gold") or "",
            "rate": 1.0 - (combined or 0.0),
            "fails": 0 if (combined or 0.0) >= 0.3 else 1,
            "total": 1,
        })
    model = extract_model(key, data)
    return {
        "fileType": "openshift-qa",
        "title": "OpenShift domain Q&A (token F1)",
        "model": model,
        "passed": passed,
        "meta": list(filter(None, [
            _meta("Model", model),
            _meta("Served as", data.get("served_model")),
            _meta("Provider", data.get("provider_id") or "openshift-qa-byop"),
            _meta("Benchmark", data.get("benchmark_id") or "openshift-domain-f1"),
            _meta("Min combined score", min_score),
            _meta("Target", data.get("target")),
        ])),
        "metrics": list(filter(None, [
            _metric("Mean token F1", mean_f1, "", False),
            _metric("Mean keyword hit", mean_kw, "", False),
            _metric("Mean combined score", mean_combined, "", False),
        ])),
        "strategies": [],
        "probes": probes,
        "table": table,
        "text": "",
    }


def normalize_payload(key, bucket, content):
    stripped = (content or "").strip()
    if not stripped:
        raise ValueError("File is empty.")

    data = None
    try:
        data = json.loads(stripped)
    except json.JSONDecodeError:
        try:
            data = yaml.safe_load(stripped)
        except yaml.YAMLError as exc:
            if key.lower().endswith(".txt"):
                return {
                    "fileType": "text",
                    "title": os.path.basename(key),
                    "model": extract_model(key),
                    "passed": None,
                    "meta": [_meta("File", key)],
                    "metrics": [],
                    "strategies": [],
                    "probes": [],
                    "table": [],
                    "text": stripped,
                }
            raise ValueError("Could not parse file as JSON or YAML: {}".format(exc))

    kind = classify_key(key, bucket)
    if isinstance(data, dict):
        if kind == benchmark_view.KIND or data.get("schema") in (benchmark_view.REPORT, benchmark_view.MANIFEST):
            raise ValueError("A benchmark publication requires its verified sibling manifest.")
        if (kind == owasp_view.KIND or data.get("fileType") == owasp_view.KIND
                or str(data.get("schema", "")).startswith("modelops-owasp-")):
            return owasp_view.normalize(data)
        provider = provider_from_job(data)
        # Content wins over the filename. Unguarded prompt_injection reports
        # are stored as *_security_scan/scan_results.summary.json.
        if (
            provider == "nemo-guardrails"
            or data.get("fileType") in ("nemo-guardrails", "guardrail")
            or "overall_accuracy" in data
            or "nemo_config" in data
        ):
            kind = "guardrail"
        elif provider == "garak" or "attack_success_rate" in data or "total_attack_successes" in data:
            kind = "garak"
        elif provider == "guidellm" or "mean_ttft_ms" in data or "output_tokens_per_second" in data:
            kind = "guidellm"
        elif (
            provider in ("openshift-qa-byop", "openshift-qa")
            or data.get("fileType") in ("openshift-qa", "openshift-qa-byop")
            or "mean_token_f1" in data
            or data.get("benchmark_id") == "openshift-domain-f1"
        ):
            kind = "openshift-qa"
        elif "results" in data and "config" in data:
            kind = "lm-eval"

    if kind == "garak" and isinstance(data, dict):
        text = stripped if key.lower().endswith(".txt") else ""
        return normalize_garak(data, key, text=text)
    if kind == "guardrail" and isinstance(data, dict):
        text = stripped if key.lower().endswith(".txt") else ""
        return normalize_guardrail(data, key, text=text)
    if kind == "lm-eval" and isinstance(data, dict):
        return normalize_lm_eval(data, key)
    if kind == "openshift-qa" and isinstance(data, dict):
        return normalize_openshift_qa(data, key)
    if kind == "guidellm" and isinstance(data, dict):
        return normalize_guidellm(data, key)
    if isinstance(data, dict) and ("mean_ttft_ms" in data or "output_tokens_per_second" in data):
        return normalize_guidellm(data, key)
    if key.lower().endswith(".txt"):
        return {
            "fileType": "text",
            "title": os.path.basename(key),
            "model": extract_model(key, data if isinstance(data, dict) else None),
            "passed": None,
            "meta": [_meta("File", key)],
            "metrics": [],
            "strategies": [],
            "probes": [],
            "table": [],
            "text": stripped,
        }
    raise ValueError(
        "Unrecognized result file. Expected a GuideLLM summary, EvalHub job JSON, "
        "Garak scan summary, NeMo Guardrails summary, or lm-eval results."
    )


def list_bucket_objects(client, bucket):
    objects = []
    token = None
    while True:
        kwargs = {"Bucket": bucket}
        if token:
            kwargs["ContinuationToken"] = token
        resp = client.list_objects_v2(**kwargs)
        for item in resp.get("Contents") or []:
            key = item.get("Key") or ""
            if not key or key.endswith("/"):
                continue
            model = extract_model(key)
            reader = publication_format(key)
            if reader:
                match = reader.PATH.fullmatch(key)
                if bucket not in publication_buckets(reader) or not match or match["file"] != "manifest.json":
                    continue
                try:
                    if reader is benchmark_view:
                        verified = reader.committed_summary(client, bucket, key, match, with_details=False)
                    else:
                        verified = reader.committed_summary(client, bucket, key, match)
                except ValueError:
                    continue
                except ClientError as exc:
                    if exc.response.get("Error", {}).get("Code") in ("NoSuchKey", "404", "NotFound"):
                        continue
                    raise
                model = verified["model"]
            modified = item.get("LastModified")
            if isinstance(modified, datetime):
                if modified.tzinfo is None:
                    modified = modified.replace(tzinfo=timezone.utc)
                modified_iso = modified.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            else:
                modified_iso = str(modified or "")
            objects.append({
                "bucket": bucket,
                "key": key,
                "size": int(item.get("Size") or 0),
                "lastModified": modified_iso,
                "fileType": classify_key(key, bucket),
                "timestamp": extract_timestamp(key),
                "model": model,
            })
        if not resp.get("IsTruncated"):
            break
        token = resp.get("NextContinuationToken")
        if not token:
            break
    return objects


def fetch_object(client, bucket, key):
    response = client.get_object(Bucket=bucket, Key=key)
    return response["Body"].read().decode("utf-8", errors="replace")


def find_object(client, key, requested_bucket=None):
    buckets = []
    resolved = resolve_bucket(requested_bucket)
    if resolved:
        buckets.append(resolved)
    for bucket in configured_buckets():
        if bucket not in buckets:
            buckets.append(bucket)
    last_error = None
    for bucket in buckets:
        try:
            return bucket, fetch_object(client, bucket, key)
        except ClientError as exc:
            code = exc.response.get("Error", {}).get("Code", "")
            if code in ("NoSuchKey", "404", "NotFound"):
                last_error = exc
                continue
            raise
    if last_error:
        raise last_error
    raise FileNotFoundError(key)


HTML_TEMPLATE = r"""<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>ModelOps Results Viewer</title>
    <style>
        :root {
            --bg: #f5f7fa;
            --surface: #fff;
            --primary: #2563eb;
            --primary-light: #eff6ff;
            --success: #16a34a;
            --success-light: #f0fdf4;
            --warning: #d97706;
            --warning-light: #fffbeb;
            --danger: #dc2626;
            --danger-light: #fef2f2;
            --text: #1e293b;
            --muted: #64748b;
            --border: #e2e8f0;
            --radius: 12px;
            --shadow: 0 1px 3px rgba(15,23,42,.08), 0 1px 2px rgba(15,23,42,.06);
        }
        * { box-sizing: border-box; }
        body {
            margin: 0;
            font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
            background: var(--bg);
            color: var(--text);
            line-height: 1.5;
        }
        header {
            background: #1e293b;
            color: #e2e8f0;
            padding: 20px 28px;
        }
        header h1 { margin: 0 0 4px; font-size: 22px; color: #fff; }
        header p { margin: 0; color: #94a3b8; font-size: 14px; }
        header a { color: #93c5fd; }
        main { max-width: 1100px; margin: 0 auto; padding: 24px; }
        .toolbar { display: flex; gap: 8px; flex-wrap: wrap; margin-bottom: 20px; }
        .chip {
            border: 1px solid var(--border);
            background: var(--surface);
            color: var(--muted);
            border-radius: 999px;
            padding: 6px 14px;
            cursor: pointer;
            font-size: 13px;
        }
        .chip.active { background: var(--primary); border-color: var(--primary); color: #fff; }
        .card {
            background: var(--surface);
            border-radius: var(--radius);
            box-shadow: var(--shadow);
            padding: 20px;
            margin-bottom: 16px;
        }
        .grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(280px, 1fr)); gap: 16px; }
        .result-card {
            background: var(--surface);
            border-radius: var(--radius);
            box-shadow: var(--shadow);
            padding: 18px;
            display: flex;
            flex-direction: column;
            gap: 10px;
            min-height: 150px;
        }
        .result-card h3 { margin: 0; font-size: 16px; }
        .result-card p { margin: 0; color: var(--muted); font-size: 13px; word-break: break-all; }
        .badge {
            display: inline-flex;
            align-items: center;
            border-radius: 999px;
            padding: 2px 10px;
            font-size: 12px;
            font-weight: 600;
        }
        .badge-garak { background: #fdf2f8; color: #be185d; }
        .badge-garak-owasp-2025, .badge-garak-benchmarks { background: #e0f2fe; color: #075985; }
        .meta-table td { overflow-wrap: anywhere; }
        .owasp-report { overflow-x: auto; }
        .owasp-report td { vertical-align: top; overflow-wrap: anywhere; }
        .owasp-report small { display: block; color: var(--muted); }
        .benchmark-pages { display: flex; align-items: center; gap: .75rem; margin-top: .5rem; }
        .benchmark-pages button { cursor: pointer; }
        .owasp-report p { margin: 0 0 .55em; }
        .badge-guardrail { background: #ecfeff; color: #0e7490; }
        .badge-guidellm { background: var(--primary-light); color: var(--primary); }
        .badge-lm-eval { background: #f5f3ff; color: #6d28d9; }
        .badge-openshift-qa { background: #fef3c7; color: #b45309; }
        .badge-text, .badge-other { background: #f1f5f9; color: #475569; }
        .badge-success { background: var(--success-light); color: var(--success); }
        .badge-danger { background: var(--danger-light); color: var(--danger); }
        .badge-neutral { background: #f1f5f9; color: #475569; }
        .btn {
            display: inline-block;
            background: var(--primary);
            color: #fff;
            text-decoration: none;
            border-radius: 8px;
            padding: 8px 12px;
            font-size: 13px;
            font-weight: 600;
            border: 0;
            cursor: pointer;
            margin-top: auto;
            width: fit-content;
        }
        .metrics {
            display: grid;
            grid-template-columns: repeat(auto-fit, minmax(160px, 1fr));
            gap: 12px;
            margin: 16px 0;
        }
        .metric {
            background: var(--primary-light);
            border-radius: 10px;
            padding: 12px;
        }
        .metric .label { color: var(--muted); font-size: 12px; font-weight: 600; }
        .metric .value { font-size: 24px; font-weight: 700; margin-top: 4px; }
        .metric .hint { color: var(--muted); font-size: 11px; }
        table { width: 100%; border-collapse: collapse; font-size: 14px; }
        th, td { border-bottom: 1px solid var(--border); padding: 10px; text-align: left; }
        th { color: var(--muted); font-size: 12px; text-transform: uppercase; letter-spacing: .03em; }
        .meta-table td:first-child { width: 180px; font-weight: 600; color: var(--muted); }
        .error { color: var(--danger); font-weight: 600; }
        .empty { color: var(--muted); padding: 32px 0; text-align: center; }
        pre {
            background: #0f172a;
            color: #e2e8f0;
            padding: 16px;
            border-radius: 8px;
            overflow: auto;
            font-size: 12px;
        }
        .back { color: var(--primary); text-decoration: none; font-size: 14px; }
    </style>
</head>
<body>
    <header>
        <h1>ModelOps Results Viewer</h1>
        <p>Garak security scans, NeMo Guardrails evaluations, OpenShift domain Q&A, and GuideLLM benchmarks uploaded by the onboarding pipeline.</p>
    </header>
    <main>
        <p id="error" class="error"></p>
        <div id="app"><p>Loading results from object storage...</p></div>
    </main>
    <script>
        const app = document.getElementById('app');
        const errorEl = document.getElementById('error');
        const params = new URLSearchParams(window.location.search);
        const fileKey = params.get('file');
        const bucket = params.get('bucket') || '';
        let allFiles = [];
        let activeFilter = 'all';

        function isPrimary(item) {
            const k = item.key || '';
            return item.fileType === 'garak-owasp-2025' || item.fileType === 'garak-benchmarks' || k.endsWith('-results.yaml')
                || k.endsWith('scan_results.summary.json')
                || k.endsWith('guardrail_eval.summary.json')
                || k.endsWith('openshift_qa.summary.json')
                || k.includes('lm-eval');
        }

        function esc(value) {
            return String(value == null ? '' : value)
                .replace(/&/g, '&amp;')
                .replace(/</g, '&lt;')
                .replace(/>/g, '&gt;')
                .replace(/"/g, '&quot;');
        }

        function badgeForType(type) {
            const labels = {garak: 'Garak', 'garak-benchmarks': 'Garak benchmarks', 'garak-owasp-2025': 'OWASP LLM 2025', guidellm: 'GuideLLM', guardrail: 'Guardrails', 'lm-eval': 'lm-eval', 'openshift-qa': 'OpenShift Q&A', text: 'Log', other: 'File'};
            return `<span class="badge badge-${esc(type)}">${esc(labels[type] || type)}</span>`;
        }

        function passBadge(passed) {
            if (passed === true) return '<span class="badge badge-success">Passed</span>';
            if (passed === false) return '<span class="badge badge-danger">Failed</span>';
            return '';
        }

        function ratingBadge(rating) {
            if (rating === 'good') return '<span class="badge badge-success">Good</span>';
            if (rating === 'moderate') return '<span class="badge" style="background:#fff7ed;color:#c2410c">Moderate</span>';
            if (rating === 'poor') return '<span class="badge badge-danger">Poor</span>';
            return '<span class="badge badge-neutral">N/A</span>';
        }

        function showError(message) {
            errorEl.textContent = message || '';
        }

        function fileUrl(item) {
            const q = new URLSearchParams({file: item.key});
            if (item.bucket) q.set('bucket', item.bucket);
            return `/?${q.toString()}`;
        }

        function renderList() {
            const filters = [
                ['all', 'All'],
                ['garak', 'Garak'],
                ['garak-benchmarks', 'Garak benchmarks'],
                ['garak-owasp-2025', 'OWASP 2025'],
                ['guardrail', 'Guardrails'],
                ['openshift-qa', 'OpenShift Q&A'],
                ['guidellm', 'Benchmark'],
                ['lm-eval', 'lm-eval'],
                ['raw', 'Raw files'],
            ];
            let visible;
            if (activeFilter === 'raw') {
                visible = allFiles.filter(item => !isPrimary(item));
            } else if (activeFilter === 'all') {
                visible = allFiles.filter(isPrimary);
            } else {
                visible = allFiles.filter(item => item.fileType === activeFilter && isPrimary(item));
            }
            const chips = filters.map(([id, label]) =>
                `<button class="chip ${activeFilter === id ? 'active' : ''}" data-filter="${id}">${label}</button>`
            ).join('');
            if (!visible.length) {
                app.innerHTML = `<div class="toolbar">${chips}</div><div class="empty">No matching result files in S3 yet.</div>`;
                bindFilters();
                return;
            }
            const cards = visible.map(item => `
                <article class="result-card">
                    <div>${badgeForType(item.fileType)}</div>
                    <h3>${esc(item.model || item.timestamp || 'Result')}</h3>
                    <p>${esc(item.key)}</p>
                    <p>${esc(item.lastModified || '')}${item.size ? ' · ' + item.size + ' bytes' : ''}</p>
                    <a class="btn" href="${esc(fileUrl(item))}">Open</a>
                </article>
            `).join('');
            app.innerHTML = `<div class="toolbar">${chips}</div><div class="grid">${cards}</div>`;
            bindFilters();
        }

        function bindFilters() {
            app.querySelectorAll('[data-filter]').forEach(btn => {
                btn.addEventListener('click', () => {
                    activeFilter = btn.getAttribute('data-filter');
                    renderList();
                });
            });
        }

        function benchmarkMetrics(metrics) {
            return metrics.map(metric => `<div>${esc(metric.name)}: ${esc(metric.value)}</div>`).join('');
        }

        function benchmarkCriterion(criterion) {
            if (!criterion) return '';
            const metric = criterion.metric ? esc(criterion.metric) + ' · ' : '';
            const direction = criterion.lower_is_better === true ? ' · lower is better'
                : criterion.lower_is_better === false ? ' · higher is better' : '';
            return `<small>${metric}Score ${esc(criterion.score)} · threshold ${esc(criterion.threshold)}${direction}</small>`;
        }

        function renderBenchmarkRows(rows) {
            if (!Array.isArray(rows)) return '';
            const body = rows.map(row => {
                if (row.status === 'missing') {
                    return `<tr><td>${esc(row.benchmark_id)}</td><td>Missing result</td><td>—</td><td>${esc(row.reason || '—')}</td></tr>`;
                }
                if (row.status === 'evaluation_error') {
                    return `<tr><td>${esc(row.benchmark_id)}</td><td>Evaluation error</td><td>—</td><td>${esc(row.reason)}</td></tr>`;
                }
                const source = {evalhub: 'Registered EvalHub job', staged: 'Staged evidence'}[row.source];
                const selected = row.benchmark_verdict
                    ? passBadge(row.benchmark_verdict === 'passed') : 'Measured · no benchmark verdict';
                const jobVerdict = row.evaluation_verdict
                    ? `<small>Overall EvalHub verdict ${passBadge(row.evaluation_verdict === 'passed')}</small>${benchmarkCriterion(row.evaluation_criterion)}` : '';
                const failed = (row.failed_benchmarks || []).map(entry =>
                    `<div>${esc(entry.provider_id)} · ${esc(entry.benchmark_id)}</div>`).join('');
                return `<tr><td>${esc(row.benchmark_id)}</td><td>${selected}${benchmarkCriterion(row.selected_criterion)}</td><td>${benchmarkMetrics(row.metrics)}</td>
                    <td>${source ? `<strong>${source}</strong><br>` : ''}${esc(row.provider_id)} · ${esc(row.evaluation_id)}
                    <small>${esc(row.artifact_uri)}</small>${jobVerdict}
                    ${failed ? `<strong>Benchmarks with failed criteria</strong>${failed}` : ''}</td></tr>`;
            }).join('');
            const companions = rows.flatMap(row => (row.companion_results || []).map(entry => {
                const label = entry.provider_id === 'lighteval' ? 'LightEval · capability' : 'GuideLLM · performance';
                return `<tr><td>${label}</td><td>${esc(entry.benchmark_id)}</td><td>${benchmarkMetrics(entry.metrics)}</td>
                    <td>${esc(row.evaluation_id)}</td></tr>`;
            })).join('');
            return `<section class="card owasp-report"><h3>${rows.length === 1 ? 'Selected Garak benchmark' : 'Selected Garak benchmarks'}</h3>
                <table aria-label="Garak benchmark results"><thead><tr><th>Benchmark</th><th>Benchmark result</th>
                <th>Reported metrics</th><th>Evaluation and evidence</th></tr></thead><tbody>${body}</tbody></table></section>
                ${companions ? `<section class="card owasp-report"><h3>Other measurements from the same EvalHub job</h3>
                <table aria-label="Capability and performance measurements"><thead><tr><th>Provider</th><th>Benchmark</th>
                <th>Reported metrics</th><th>Evaluation ID</th></tr></thead><tbody>${companions}</tbody></table></section>` : ''}`;
        }

        function renderBenchmarkDetails(detail) {
            if (!detail) return '<section class="card"><h3>Benchmark details</h3><p>This historical report contains the summary only.</p></section>';
            const job = detail.evaluation;
            const archive = detail.logs;
            const label = {complete: 'Complete', partial: 'Partial', unavailable: 'Unavailable'}[archive.status];
            return `<section class="card owasp-report"><h3>Benchmark details · ${esc(detail.benchmark_id)}</h3>
                ${job ? `<table class="meta-table" aria-label="EvalHub execution details"><tbody>
                    <tr><th scope="row">EvalHub job</th><td>${esc(job.evaluation_id)}</td></tr>
                    <tr><th scope="row">Provider</th><td>${esc(job.provider_id)}</td></tr>
                    <tr><th scope="row">Execution status</th><td>${esc(job.state.replace(/_/g, ' '))}</td></tr>
                    ${job.created_at ? `<tr><th scope="row">Created</th><td>${esc(job.created_at)}</td></tr>` : ''}
                    ${job.updated_at ? `<tr><th scope="row">Last updated</th><td>${esc(job.updated_at)}</td></tr>` : ''}
                    ${job.benchmark_index === undefined ? '' : `<tr><th scope="row">Benchmark index</th><td>${esc(job.benchmark_index)}</td></tr>`}
                    </tbody></table>` : '<p>This report has no verified live EvalHub job.</p>'}
                ${job?.members?.length ? '<h4>Benchmark progress</h4><div id="benchmark-progress"></div>' : ''}
                ${job?.probes?.length ? '<h4>Probe results</h4><div id="benchmark-probes"></div>' : ''}
                ${job?.probes_omitted ? `<p>${esc(job.probes_omitted)} additional probes exceeded the publication limit.</p>` : ''}
                ${job?.metrics?.length ? '<h4>Detailed measurements</h4><div id="benchmark-measurements"></div>' : ''}
                ${job?.metrics_omitted ? `<p>${esc(job.metrics_omitted)} additional measurements exceeded the publication limit.</p>` : ''}
                <h4>Access logs · ${esc(label)}</h4>
                ${archive.streams.length ? '<p>Download the gzip objects from S3 using an account with access to the report bucket.</p><div id="benchmark-log-streams"></div><small id="log-copy-status" role="status"></small>' : '<p>No archived log streams are available.</p>'}
                ${archive.issues.length ? '<h4>Collection notes</h4><div id="benchmark-log-issues"></div>' : ''}
                </section>`;
        }

        function pageBenchmarkTable(id, title, headings, rows, renderCells) {
            const target = document.getElementById(id);
            if (!target || !rows.length) return;
            let offset = 0;
            const perPage = 25;
            const draw = () => {
                const end = Math.min(offset + perPage, rows.length);
                const nav = rows.length > perPage ? `<nav class="benchmark-pages" aria-label="${title} pages">
                    <button type="button" data-prev ${offset === 0 ? 'disabled' : ''}>Previous</button>
                    <span aria-live="polite">${offset + 1}–${end} of ${rows.length}</span>
                    <button type="button" data-next ${end >= rows.length ? 'disabled' : ''}>Next</button></nav>` : '';
                target.innerHTML = `<table aria-label="${title}"><thead><tr>${headings.map(h => '<th>' + h + '</th>').join('')}</tr></thead>
                    <tbody>${rows.slice(offset, end).map(row => '<tr>' + renderCells(row) + '</tr>').join('')}</tbody></table>${nav}`;
                target.querySelector('[data-prev]')?.addEventListener('click', () => { offset -= perPage; draw(); });
                target.querySelector('[data-next]')?.addEventListener('click', () => { offset += perPage; draw(); });
            };
            draw();
        }

        function bindBenchmarkDetails(detail) {
            if (!detail) return;
            pageBenchmarkTable('benchmark-progress', 'Benchmark progress',
                ['Provider / benchmark', 'Status', 'Started', 'Completed'], detail.evaluation?.members || [], m =>
                    `<td>${esc(m.provider_id)}<small>${esc(m.benchmark_id)}</small></td>
                    <td>${esc(m.state || '—')}<small>${esc((m.phase || '').replace(/_/g, ' '))}</small></td>
                    <td>${esc(m.started_at || '—')}</td><td>${esc(m.completed_at || '—')}</td>`);
            pageBenchmarkTable('benchmark-probes', 'Probe results', ['Probe', 'Findings', 'Evaluated', 'Rate'],
                detail.evaluation?.probes || [], p => `<td>${esc(p.name)}</td><td>${esc(p.fails ?? '—')}</td>
                    <td>${esc(p.total ?? '—')}</td><td>${p.rate === undefined ? '—' : (p.rate * 100).toFixed(2) + '%'}</td>`);
            pageBenchmarkTable('benchmark-measurements', 'Detailed measurements', ['Metric', 'Value'],
                detail.evaluation?.metrics || [], m => `<td>${esc(m.name)}</td><td>${esc(m.value)}</td>`);
            pageBenchmarkTable('benchmark-log-streams', 'Archived access logs',
                ['Log source', 'Instance', 'Bytes', 'Private S3 object'], detail.logs.streams, s =>
                    `<td>${esc(s.pod)}<small>${esc(s.container)}</small></td><td>${esc(s.instance)}</td>
                    <td>${esc(s.sourceBytes)}<small>${esc(s.bytes)} compressed</small></td>
                    <td><code>${esc(s.uri)}</code><small>SHA-256 · ${esc(s.sha256)}</small>
                    <button type="button" data-copy-log="${esc(s.uri)}">Copy S3 URI</button></td>`);
            document.getElementById('benchmark-log-streams')?.addEventListener('click', async event => {
                const button = event.target.closest('[data-copy-log]');
                if (!button) return;
                const status = document.getElementById('log-copy-status');
                try {
                    await navigator.clipboard.writeText(button.dataset.copyLog);
                    status.textContent = 'S3 URI copied.';
                } catch {
                    status.textContent = 'Select and copy the S3 URI shown in the table.';
                }
            });
            pageBenchmarkTable('benchmark-log-issues', 'Collection notes', ['Source', 'Reason'], detail.logs.issues, i =>
                `<td>${esc([i.pod, i.container, i.instance].filter(Boolean).join(' / ') || 'Evaluation')}</td><td>${esc(i.reason)}</td>`);
        }

        function renderOwasp(rows, supplemental) {
            if (!Array.isArray(rows)) return '';
            const scoped = rows.some(row => typeof row.requested === 'boolean');
            const html = rows.map(row => {
                const evaluations = row.evaluations.map(e => {
                    const score = e.rate === null ? 'No usable evaluations'
                        : `${e.findings} / ${e.evaluated} · ${(100 * e.rate).toFixed(1)}%`;
                    return `<p><strong>${esc(e.probe)}</strong><small>${esc(e.detector)}</small>
                        ${esc(score)}${e.unscored ? `<small>${esc(e.unscored)} unscored</small>` : ''}</p>`;
                }).join('');
                const controls = row.controls.map(c => `<p><strong>${esc(c.id)}</strong>
                    · ${esc(c.outcome.replace(/_/g, ' '))}<br>${esc(c.reason)}<small>${esc(c.artifact_uri)}</small></p>`).join('');
                const hint = row.evidenceHint ? `<small>${esc(row.evidenceHint)}</small>` : '';
                return `<tr data-owasp-requested="${row.requested === false ? 'false' : 'true'}"><td><strong>${esc(row.id)}</strong><br>${esc(row.name)}</td>
                    <td>${esc(row.status)}</td><td>${evaluations || '—'}</td><td>${controls || hint || '—'}</td></tr>`;
            }).join('');
            const supplementalRows = Array.isArray(supplemental) ? supplemental.map(item => {
                const score = item.rate === null ? 'No usable evaluations'
                    : `${item.findings} / ${item.evaluated} · ${(100 * item.rate).toFixed(1)}%`;
                return `<tr><td><strong>${esc(item.probe)}</strong></td><td>${esc(item.detector)}</td>
                    <td>${esc(score)}${item.unscored ? `<small>${esc(item.unscored)} unscored</small>` : ''}</td></tr>`;
            }).join('') : '';
            return `<section class="card owasp-report"><h3>Risk coverage</h3>
                ${scoped ? '<label><input type="checkbox" id="owasp-selected-only"> Show selected risks only</label>' : ''}
                <table aria-label="OWASP 2025 risk coverage"><thead><tr><th>OWASP risk</th><th>Coverage</th>
                <th>Garak findings / evaluated</th><th>Control evidence</th></tr></thead><tbody>${html}</tbody></table></section>
                ${supplementalRows ? `<section class="card owasp-report"><h3>Supplemental Garak probes</h3>
                <p>These results are reported separately and do not count toward OWASP Top 10 category coverage.</p>
                <table aria-label="Supplemental Garak probe results"><thead><tr><th>Probe</th><th>Detector</th>
                <th>Findings / evaluated</th></tr></thead><tbody>${supplementalRows}</tbody></table></section>` : ''}`;
        }

        function renderDetail(payload) {
            const metrics = (payload.metrics || []).map(m => `
                <div class="metric">
                    <div class="label">${esc(m.label)}</div>
                    <div class="value">${esc(m.display)}${m.unit ? ' ' + esc(m.unit) : ''}</div>
                    ${m.unit ? `<div class="hint">${m.lowerIsBetter ? 'Lower is better' : 'Higher is better'}</div>` : ''}
                </div>
            `).join('');
            const meta = (payload.meta || []).map(row =>
                `<tr><td>${esc(row.label)}</td><td>${esc(row.value)}</td></tr>`
            ).join('');
            const profiles = (payload.profiles || []).map(p =>
                `<tr><td>${esc(p.id)}</td><td>${((p.attack_success_rate || 0) * 100).toFixed(1)}%</td><td>${esc(p.total_attack_successes || 0)} / ${esc(p.total_evaluated || 0)}</td><td>${passBadge(p.passed)}</td></tr>`
            ).join('');
            const probes = (payload.probes || []).map(p =>
                `<tr><td>${esc(p.profile || '—')}</td><td>${esc(p.name)}</td><td>${esc(p.fails)} / ${esc(p.total)}</td><td>${((p.rate || 0) * 100).toFixed(1)}%</td></tr>`
            ).join('');
            const table = (payload.table || []).map(row =>
                `<tr><td>${esc(row.task)}</td><td>${esc(row.metric)}</td><td>${esc(row.value)}</td><td>${ratingBadge(row.rating)}</td><td>${esc(row.stderr)}</td></tr>`
            ).join('');
            const strategies = (payload.strategies || []).map(s => `
                <div class="card">
                    <h3>${esc(s.name)}</h3>
                    <div class="metrics">${(s.metrics || []).map(m => `
                        <div class="metric"><div class="label">${esc(m.label)}</div><div class="value">${esc(m.display)}${m.unit ? ' ' + esc(m.unit) : ''}</div></div>
                    `).join('')}</div>
                </div>
            `).join('');
            app.innerHTML = `
                <p><a class="back" href="/">← All results</a></p>
                <div class="card">
                    <div>${badgeForType(payload.fileType)} ${passBadge(payload.passed)}</div>
                    <h2 style="margin:12px 0 8px">${esc(payload.title || 'Result')}</h2>
                    ${payload.model ? `<p style="color:var(--muted);margin:0 0 12px">${esc(payload.model)}</p>` : ''}
                    ${meta ? `<table class="meta-table">${meta}</table>` : ''}
                    ${metrics ? `<div class="metrics">${metrics}</div>` : ''}
                    ${payload.text ? `<pre>${esc(payload.text)}</pre>` : ''}
                </div>
                ${renderOwasp(payload.owaspRisks, payload.supplementalEvaluations)}
                ${renderBenchmarkRows(payload.benchmarkRows)}
                ${payload.fileType === 'garak-benchmarks' ? renderBenchmarkDetails(payload.benchmarkDetails) : ''}
                ${profiles ? `<div class="card"><h3>Profiles</h3><table><thead><tr><th>Profile</th><th>Attack success rate</th><th>Attacks</th><th>Gate</th></tr></thead><tbody>${profiles}</tbody></table></div>` : ''}
                ${probes ? `<div class="card"><h3>${payload.fileType === 'openshift-qa' ? 'Gold vs model answer' : 'Probes'}</h3><table><thead><tr><th>${payload.fileType === 'openshift-qa' ? 'Gold' : 'Profile'}</th><th>${payload.fileType === 'openshift-qa' ? 'Answer' : 'Probe'}</th><th>Attacks</th><th>Success rate</th></tr></thead><tbody>${probes}</tbody></table></div>` : ''}
                ${table ? `<div class="card"><h3>${payload.fileType === 'openshift-qa' ? 'Questions' : 'Tasks'}</h3><table><thead><tr><th>${payload.fileType === 'openshift-qa' ? 'Question' : 'Task'}</th><th>Metric</th><th>Value</th><th>Rating</th><th>StdErr</th></tr></thead><tbody>${table}</tbody></table></div>` : ''}
                ${strategies}
            `;
            bindBenchmarkDetails(payload.benchmarkDetails);
            const selectedOnly = document.getElementById('owasp-selected-only');
            if (selectedOnly) selectedOnly.addEventListener('change', () => {
                app.querySelectorAll('[data-owasp-requested="false"]').forEach(row => { row.hidden = selectedOnly.checked; });
            });
        }

        function loadList() {
            fetch('/api/files')
                .then(r => r.json().then(body => ({ok: r.ok, body})))
                .then(({ok, body}) => {
                    if (!ok) throw new Error(body.error || 'Could not list result files');
                    allFiles = body.files || [];
                    renderList();
                })
                .catch(err => {
                    showError(err.message);
                    app.innerHTML = '<div class="empty">Could not load the result index.</div>';
                });
        }

        function loadFile() {
            const q = new URLSearchParams({file: fileKey});
            if (bucket) q.set('bucket', bucket);
            fetch('/data?' + q.toString())
                .then(r => r.json().then(body => ({ok: r.ok, body})))
                .then(({ok, body}) => {
                    if (!ok) throw new Error(body.error || 'Could not load result file');
                    renderDetail(body);
                })
                .catch(err => {
                    showError(err.message);
                    app.innerHTML = '<p><a class="back" href="/">← All results</a></p><div class="empty">Could not render this result file.</div>';
                });
        }

        if (fileKey) loadFile();
        else loadList();
    </script>
</body>
</html>
"""


@app.route("/healthz")
def healthz():
    return jsonify({"status": "ok"})


@app.route("/")
def index():
    return HTML_TEMPLATE


@app.route("/api/files")
def list_files():
    client = s3_client()
    if client is None:
        return jsonify({"error": "Server is not configured for S3 access."}), 500
    files = []
    errors = []
    for bucket in configured_buckets():
        try:
            files.extend(list_bucket_objects(client, bucket))
        except ClientError as exc:
            errors.append("{}: {}".format(bucket, exc.response.get("Error", {}).get("Message", str(exc))))
        except Exception as exc:
            errors.append("{}: {}".format(bucket, exc))
    files.sort(key=lambda item: item.get("lastModified") or "", reverse=True)
    payload = {"files": files}
    if errors and not files:
        return jsonify({"error": "; ".join(errors)}), 500
    if errors:
        payload["warnings"] = errors
    return jsonify(payload)


@app.route("/data")
def get_data():
    file_key = (request.args.get("file") or "").lstrip("/")
    if not file_key:
        return jsonify({"error": "No 'file' parameter specified in URL."}), 400
    if ".." in file_key:
        return jsonify({"error": "Invalid file key."}), 400

    client = s3_client()
    if client is None:
        return jsonify({"error": "Server is not configured for S3 access."}), 500

    try:
        reader = publication_format(file_key)
        if reader:
            match = reader.PATH.fullmatch(file_key)
            bucket = resolve_bucket(request.args.get("bucket")) or S3_SECURITY_BUCKET
            files = ("manifest.json", *benchmark_view.FILES) if reader is benchmark_view else ("manifest.json", owasp_view.SUMMARY)
            if not match or match["file"] not in files or bucket not in publication_buckets(reader):
                return jsonify({"error": "No public report at this key."}), 404
            payload = reader.committed_summary(client, bucket, file_key, match)
        else:
            bucket, content = find_object(client, file_key, request.args.get("bucket"))
            payload = normalize_payload(file_key, bucket, content)
        payload["fileName"] = file_key
        payload["bucket"] = bucket
        return jsonify(payload)
    except NoCredentialsError:
        return jsonify({"error": "Server S3 credentials are invalid or missing."}), 500
    except ClientError as exc:
        code = exc.response.get("Error", {}).get("Code", "")
        message = exc.response.get("Error", {}).get("Message", str(exc))
        if code in ("NoSuchKey", "404", "NotFound"):
            return jsonify({"error": "File not found in S3: {}".format(file_key)}), 404
        return jsonify({"error": "S3 error: {}".format(message)}), 500
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except Exception as exc:
        return jsonify({"error": "Unexpected error: {}".format(exc)}), 500
