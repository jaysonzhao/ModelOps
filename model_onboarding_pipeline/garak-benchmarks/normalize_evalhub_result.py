"""Export verified metrics from an existing EvalHub GET evaluation job response. No network calls."""

import argparse
import hashlib
import json
import math
from pathlib import Path
import re
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "owasp-scan"))
from benchmark_reports import (
    BENCHMARKS, COMPANION_ID, DIGEST, INPUT_SCHEMA, INPUT_SCHEMA_V2, METRIC_NAME, PROVIDERS, UID, distinct_keys, reported_row, require,
)


def parse_document(data):
    def invalid_constant(_value):
        raise ValueError("Non-finite constant in input JSON.")

    record = json.loads(data.decode("utf-8"), object_pairs_hook=distinct_keys, parse_constant=invalid_constant)
    require(isinstance(record, dict), "Expected a JSON object.")
    return record


LIVE_PROVIDERS = ("lighteval", "guidellm")
PROVIDER_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")


def benchmark_identity(row):
    require(isinstance(row, dict), "Invalid EvalHub benchmark record.")
    provider, identifier = row.get("provider_id"), row.get("id")
    require(isinstance(provider, str) and PROVIDER_ID.fullmatch(provider)
            and isinstance(identifier, str) and COMPANION_ID.fullmatch(identifier),
            "Invalid provider or benchmark identifier.")
    return provider, identifier


def indexed_rows(rows, *, configuration=False):
    require(isinstance(rows, list) and 1 <= len(rows) <= 128,
            "Expected 1 to 128 complete EvalHub benchmark records.")
    indexed = {}
    positions = set()
    for position, row in enumerate(rows):
        key = benchmark_identity(row)
        # The config uses array order. The API puts benchmark_index on each status/result.
        # Permit missing indices only for a legacy response containing one benchmark.
        default = position if configuration or len(rows) == 1 else None
        index = row.get("benchmark_index", default)
        require(type(index) is int and 0 <= index < len(rows) and index not in positions
                and (not configuration or index == position), "Invalid or duplicate EvalHub benchmark indices.")
        require(key not in indexed, "Expected exactly one record for each benchmark and provider.")
        indexed[key] = (index, row)
        positions.add(index)
    return indexed


def primary_metric(config, result):
    metrics = result.get("metrics", {})
    require(isinstance(metrics, dict), "Missing EvalHub results.benchmarks[].metrics.")
    declared = config["primary_score"] if config.get("primary_score") is not None else {}
    scoring = result["test"] if result.get("test") is not None else {}
    require(isinstance(declared, dict) and isinstance(scoring, dict), "Invalid primary score declaration.")
    configured_name = declared.get("metric")
    scored_name = scoring.get("primary_score_metric")
    require(not declared or isinstance(configured_name, str) and configured_name.strip(),
            "The benchmark configuration names no primary metric.")
    if configured_name:
        require(configured_name in metrics and type(metrics[configured_name]) in (float, int)
                and math.isfinite(metrics[configured_name]), "The declared primary metric is missing or non-numeric.")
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
    return scored_name or configured_name


def selected_metrics(primary, result, requested):
    metrics = result.get("metrics")
    require(isinstance(metrics, dict) and metrics, "Missing EvalHub results.benchmarks[].metrics.")
    names = requested or [primary]
    require(all(isinstance(name, str) and name in metrics for name in names),
            "Missing requested metric or primary metric. Select an actual metrics key with --metric.")
    return [{"name": name, "value": metrics[name]} for name in names]


def available_metrics(primary, result, *, prefer_primary=False):
    values = result.get("metrics")
    require(isinstance(values, dict), "Missing EvalHub benchmark metrics.")
    names = [name for name, value in values.items() if METRIC_NAME.fullmatch(name)
             and type(value) in (float, int) and math.isfinite(value)]
    require(names, "Missing numeric benchmark metrics.")
    if len(names) > 32 or (primary and prefer_primary):
        return selected_metrics(primary, result, ())
    return selected_metrics(primary, result, names)


def recorded_test(test, criteria, *, score_key):
    expected = None
    if criteria is not None:
        require(isinstance(criteria, dict), "Invalid declared EvalHub pass criteria.")
        expected = criteria.get("threshold")
        require(type(expected) in (int, float) and math.isfinite(expected),
                "Declared EvalHub pass criteria require a finite threshold.")
        require(isinstance(test, dict) and "pass" in test, "Missing verdict for a declared EvalHub criterion.")
    if test is None:
        return None, None
    require(isinstance(test, dict), "Invalid EvalHub test record.")
    if "pass" not in test:
        require("threshold" not in test, "EvalHub supplied a threshold without a pass/fail verdict.")
        return None, None
    require(type(test["pass"]) is bool, "Invalid EvalHub test.pass value.")
    score, threshold = test.get(score_key), test.get("threshold")
    require(all(type(value) in (int, float) and math.isfinite(value) for value in (score, threshold)),
            "EvalHub supplied a verdict without a finite score and threshold.")
    if expected is not None:
        require(math.isclose(expected, threshold, rel_tol=1e-6, abs_tol=1e-45),
                "The recorded threshold differs from the declared EvalHub criterion.")
    return ("passed" if test["pass"] else "failed"), {"score": score, "threshold": threshold}


def collection_scoring_overrides(collection, results):
    overrides = collection.get("benchmarks")
    if overrides is None:
        return {}
    require(isinstance(overrides, list) and len(overrides) <= 128, "Invalid EvalHub collection overrides.")
    configs = {}
    for row in overrides:
        require(isinstance(row, dict), "Invalid EvalHub collection override.")
        if row.get("primary_score") is None and row.get("pass_criteria") is None:
            continue  # Provider-wide parameter overrides don't declare any scoring rule.
        key = benchmark_identity(row)
        require(key in results and key not in configs, "Missing or ambiguous collection scoring override.")
        # Overrides can be sparse and unordered. Their position is unrelated to the resolved job index.
        configs[key] = (results[key][0], row)
    return configs


def verified_measurements(job, selected, metric_names, live):
    status = indexed_rows(job["status"].get("benchmarks"))
    result_section = job.get("results")
    require(isinstance(result_section, dict), "Missing EvalHub results.")
    results = indexed_rows(result_section.get("benchmarks"))
    inline, collection = job.get("benchmarks"), job.get("collection")
    require(inline is None or isinstance(inline, list), "Invalid inline EvalHub benchmark configuration.")
    if collection is not None:
        require(isinstance(collection, dict) and isinstance(collection.get("id"), str)
                and COMPANION_ID.fullmatch(collection["id"]) and not inline, "Invalid collection reference.")
    require(inline or collection or len(results) == 1, "Expected an inline benchmark list or a collection reference.")
    configs = indexed_rows(inline, configuration=True) if inline else {}
    require(status.keys() == results.keys() and (not configs or configs.keys() == results.keys()),
            "EvalHub returned inconsistent or missing benchmark records.")
    if collection:
        configs = collection_scoring_overrides(collection, results)
    require([key for key in results if key[0] in PROVIDERS and key[1] == selected[1]] == [selected],
            "Expected exactly one result for the selected Garak benchmark.")

    measurements = {}
    companions, failures = [], []
    for key, (index, row) in sorted(results.items(), key=lambda item: item[1][0]):
        status_index, progress = status[key]
        config_index, config = configs.get(key, (index, {}))
        require(status_index == index == config_index, "Inconsistent EvalHub benchmark indices.")
        require(progress.get("status") == "completed", "EvalHub benchmark is not completed.")
        primary = primary_metric(config, row)
        verdict, criterion = recorded_test(row.get("test"), config.get("pass_criteria"), score_key="primary_score")
        identity = {"provider_id": key[0], "benchmark_id": key[1]}
        if verdict == "failed":
            failures.append(identity)
        if key == selected:
            measurements["metrics"] = available_metrics(primary, row) if live else selected_metrics(primary, row, metric_names)
            if verdict:
                measurements["benchmark_verdict"] = verdict
                criterion["metric"] = primary
                declared = config.get("primary_score") or {}
                # EvalHub may record the resolved catalog direction only on the scored result.
                directions = [source["lower_is_better"] for source in (declared, row["test"])
                              if "lower_is_better" in source and source["lower_is_better"] is not None]
                if directions:
                    require(all(type(value) is bool and value == directions[0] for value in directions),
                            "Invalid or conflicting EvalHub lower_is_better values.")
                    criterion["lower_is_better"] = directions[0]
                measurements["selected_criterion"] = criterion
        elif key[0] in LIVE_PROVIDERS:
            companions.append({**identity, "metrics": available_metrics(primary, row, prefer_primary=True)})

    require(len(companions) <= 32 and len(failures) <= 32, "Too many benchmark rows for a complete intake report.")
    if companions:
        measurements["companion_results"] = companions
    if failures:
        measurements["failed_benchmarks"] = failures
    overall, criterion = recorded_test(result_section.get("test"), job.get("pass_criteria"), score_key="score")
    if overall:
        measurements["evaluation_verdict"] = overall
        measurements["evaluation_criterion"] = criterion
    return measurements


def normalize(job_bytes, binding_bytes, benchmark, metric_names=(), *, live=False):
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
    measurements = verified_measurements(job, (provider, benchmark), metric_names, live)
    enriched = len(measurements) > 1 or job.get("collection") or len(status["benchmarks"]) > 1
    record = {"schema": INPUT_SCHEMA_V2 if enriched else INPUT_SCHEMA,
              "status": "completed", "intake_uid": uid, "model_digest": digest,
              "provider_id": provider, "benchmark_id": benchmark, "evaluation_id": resource["id"],
              "artifact_uri": binding.get("artifact_uri"), **measurements}
    # Apply the exact same field, name, numeric, size-of-integer and artifact-URI rules as the importer.
    reported_row(json.dumps(record, allow_nan=False).encode("utf-8"), uid, digest, benchmark, live=live)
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
