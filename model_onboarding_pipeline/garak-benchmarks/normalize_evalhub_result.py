"""Export verified metrics from an existing EvalHub GET evaluation job response. No network calls."""

import argparse
import hashlib
import json
import math
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "owasp-scan"))
from benchmark_reports import (
    BENCHMARKS, DIGEST, INPUT_SCHEMA, PROVIDERS, UID, distinct_keys, reported_row, require,
)


def parse_document(data):
    def invalid_constant(_value):
        raise ValueError("Non-finite constant in input JSON.")

    record = json.loads(data.decode("utf-8"), object_pairs_hook=distinct_keys, parse_constant=invalid_constant)
    require(isinstance(record, dict), "Expected a JSON object.")
    return record


def matching_benchmark(section, provider, benchmark):
    rows = section.get("benchmarks") if isinstance(section, dict) else None
    require(isinstance(rows, list) and all(isinstance(row, dict) for row in rows),
            "Expected an EvalHub benchmarks array.")
    matches = [row for row in rows if row.get("id") == benchmark and row.get("provider_id") == provider]
    require(len(matches) == 1, "Expected exactly one entry for the bound benchmark and provider in each section.")
    return matches[0]


def selected_metrics(job, result, provider, benchmark, requested):
    metrics = result.get("metrics")
    require(isinstance(metrics, dict) and metrics, "Missing EvalHub results.benchmarks[].metrics.")
    configs = job.get("benchmarks")
    require(configs is None or isinstance(configs, list), "Invalid inline EvalHub benchmark configuration.")
    config = matching_benchmark(job, provider, benchmark) if configs else {}
    declared = config["primary_score"] if config.get("primary_score") is not None else {}
    scoring = result["test"] if result.get("test") is not None else {}
    require(isinstance(declared, dict) and isinstance(scoring, dict), "Invalid primary score declaration.")
    configured_name = declared.get("metric")
    scored_name = scoring.get("primary_score_metric")
    require(not declared or isinstance(configured_name, str) and configured_name.strip(),
            "The benchmark configuration names no primary metric.")
    require(not configured_name or not scored_name or configured_name == scored_name,
            "The benchmark configuration and score identify different primary metrics.")
    if scoring:
        require(isinstance(scored_name, str) and scored_name in metrics,
                "The benchmark test names no corresponding reported metric.")
        raw, score = metrics[scored_name], scoring.get("primary_score")
        # EvalHub serializes BenchmarkTest.primary_score as float32. Export the original reported value.
        require(type(raw) in (int, float) and type(score) in (int, float)
                and math.isfinite(raw) and math.isfinite(score)
                and math.isclose(raw, score, rel_tol=1e-6, abs_tol=1e-45),
                "The derived primary score disagrees with the reported metric.")
    names = requested or [scored_name or configured_name]
    require(all(isinstance(name, str) and name in metrics for name in names),
            "Missing requested metric or primary metric. Select an actual metrics key with --metric.")
    return [{"name": name, "value": metrics[name]} for name in names]


def normalize(job_bytes, binding_bytes, benchmark, metric_names=()):
    job = parse_document(job_bytes)
    binding = parse_document(binding_bytes)
    require(binding.get("schema") == "modelops-evalhub-binding/1", "Unsupported trusted binding schema.")
    require(hashlib.sha256(job_bytes).hexdigest() == binding.get("job_sha256"),
            "The job JSON differs from the independently verified artifact hash.")
    require(benchmark in BENCHMARKS and benchmark == binding.get("benchmark_id"),
            "The requested benchmark differs from the binding.")
    uid, digest = binding.get("intake_uid"), binding.get("model_digest")
    require(isinstance(uid, str) and UID.fullmatch(uid) and isinstance(digest, str) and DIGEST.fullmatch(digest),
            "The binding needs the root intake UID and pulled ModelCar SHA-256 digest.")
    resource = job.get("resource")
    require(isinstance(resource, dict) and isinstance(resource.get("id"), str)
            and resource["id"] == binding.get("evaluation_id"), "Wrong EvalHub resource.id for the binding.")
    status = job.get("status")
    require(isinstance(status, dict) and status.get("state") == "completed", "EvalHub job is not completed.")
    provider = binding.get("provider_id")
    require(provider in PROVIDERS, "The binding needs a supported Garak provider.")
    progress = matching_benchmark(status, provider, benchmark)
    require(progress.get("status") == "completed", "Selected EvalHub benchmark is not completed.")
    result = matching_benchmark(job.get("results"), provider, benchmark)
    indices = [row["benchmark_index"] for row in (progress, result) if row.get("benchmark_index") is not None]
    require(all(type(index) is int and index >= 0 for index in indices) and len(set(indices)) <= 1,
            "Inconsistent EvalHub benchmark indices.")
    metrics = selected_metrics(job, result, provider, benchmark, metric_names)
    record = {"schema": INPUT_SCHEMA, "status": "completed", "intake_uid": uid, "model_digest": digest,
              "provider_id": result["provider_id"], "benchmark_id": result["id"], "evaluation_id": resource["id"],
              "artifact_uri": binding.get("artifact_uri"), "metrics": metrics}
    # Apply the exact same field, name, numeric, size-of-integer and artifact-URI rules as the importer.
    reported_row(json.dumps(record, allow_nan=False).encode("utf-8"), uid, digest, benchmark)
    return record


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--job", type=Path, required=True, help="Original completed EvalHub job response JSON")
    parser.add_argument("--binding", type=Path, required=True, help="Separately attested run-to-model binding JSON")
    parser.add_argument("--benchmark", choices=BENCHMARKS, required=True)
    parser.add_argument("--metric", action="append", dest="metric_names",
                        help="Exact numeric key in this result's metrics map. Repeat for multiple metrics.")
    args = parser.parse_args()
    try:
        output = normalize(args.job.read_bytes(), args.binding.read_bytes(), args.benchmark, args.metric_names)
    except (OSError, ValueError, OverflowError, RecursionError) as error:
        parser.exit(1, f"Cannot export EvalHub result: {error}\n")
    print(json.dumps(output, ensure_ascii=True, allow_nan=False))


if __name__ == "__main__":
    main()
