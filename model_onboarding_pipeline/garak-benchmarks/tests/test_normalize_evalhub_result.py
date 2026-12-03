"""Offline EvalHub job GET fixtures and the strict benchmark evidence consumer."""

import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

HELPERS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HELPERS))
import normalize_evalhub_result as exporter


class EvalHubExports(unittest.TestCase):
    def setUp(self):
        ref = {"id": "quality", "provider_id": "garak", "benchmark_index": 0}
        self.job = {
            "resource": {"id": "evaluation-abc", "tenant": "test-only"},
            "model": {"name": "fixture"},
            "status": {"state": "completed", "benchmarks": [{**ref, "status": "completed"}]},
            "results": {"benchmarks": [{**ref, "metrics": {"rate": 0.4, "samples": 8, "detail": {"count": 4}},
                                        "test": {"primary_score_metric": "rate", "primary_score": 0.4}}]},
            "benchmarks": [{**ref, "primary_score": {"metric": "rate"}}],
        }
        self.binding = {"schema": "modelops-evalhub-binding/1", "evaluation_id": "evaluation-abc",
                        "provider_id": "garak", "benchmark_id": "quality", "intake_uid": "root-run-uid",
                        "model_digest": "sha256:" + "a" * 64,
                        "artifact_uri": "s3://private-evidence/evaluation-abc/job.json"}

    def files(self):
        raw = json.dumps(self.job).encode()
        binding = {"job_sha256": hashlib.sha256(raw).hexdigest(), **self.binding}
        return raw, json.dumps(binding).encode()

    def convert(self, *names):
        return exporter.normalize(*self.files(), self.binding["benchmark_id"], names)

    def test_all_benchmark_ids_and_provider_identity(self):
        for name in exporter.BENCHMARKS:
            for provider in exporter.PROVIDERS:
                with self.subTest(name=name, provider=provider):
                    for section in [self.job, self.job["status"], self.job["results"]]:
                        section["benchmarks"][0].update(id=name, provider_id=provider)
                    self.binding.update(benchmark_id=name, provider_id=provider)
                    self.assertEqual(self.convert(), {
                        "schema": "modelops-garak-benchmark-evidence/1", "status": "completed",
                        "intake_uid": "root-run-uid", "model_digest": self.binding["model_digest"],
                        "provider_id": provider, "benchmark_id": name, "evaluation_id": "evaluation-abc",
                        "artifact_uri": self.binding["artifact_uri"], "metrics": [{"name": "rate", "value": 0.4}],
                    })

    def test_explicit_metrics_and_config_primary_without_test(self):
        del self.job["results"]["benchmarks"][0]["test"]
        self.assertEqual(self.convert()["metrics"], [{"name": "rate", "value": 0.4}])
        self.job.pop("benchmarks")
        self.job["collection"] = {"id": "fixed-collection"}
        with self.assertRaisesRegex(ValueError, "primary metric"):
            self.convert()
        self.assertEqual(self.convert("samples", "rate")["metrics"],
                         [{"name": "samples", "value": 8}, {"name": "rate", "value": 0.4}])
        self.job["benchmarks"] = []
        self.assertEqual(self.convert("samples")["metrics"], [{"name": "samples", "value": 8}])

    def test_incomplete_and_ambiguous_jobs(self):
        for state in ["pending", "running", "failed", "partially_failed", "cancelled"]:
            for section, field in [(self.job["status"], "state"), (self.job["status"]["benchmarks"][0], "status")]:
                with self.subTest(state=state, field=field):
                    section[field] = state
                    with self.assertRaisesRegex(ValueError, "not completed"):
                        self.convert()
                    section[field] = "completed"
        for section in [self.job, self.job["status"], self.job["results"]]:
            rows = section["benchmarks"]
            rows.append(dict(rows[0], benchmark_index=1))
            with self.assertRaisesRegex(ValueError, "exactly one"):
                self.convert()
            rows.pop()
        self.job["results"]["benchmarks"][0]["benchmark_index"] = 2
        with self.assertRaisesRegex(ValueError, "indices"):
            self.convert()

    def test_provenance_and_catalog_mismatches(self):
        for field, value in [("evaluation_id", "someone-else"), ("provider_id", "garak-kfp"),
                             ("benchmark_id", "other"), ("model_digest", "tag:latest"), ("intake_uid", ""),
                             ("job_sha256", "0" * 64), ("artifact_uri", "https://example.test/report?secret=private")]:
            with self.subTest(field=field):
                previous = dict(self.binding)
                self.binding[field] = value
                with self.assertRaises(ValueError):
                    self.convert()
                self.binding = previous
        raw, binding = self.files()
        with self.assertRaisesRegex(ValueError, "hash"):
            exporter.normalize(raw + b" ", binding, "quality")
        with self.assertRaisesRegex(ValueError, "benchmark"):
            exporter.normalize(raw, binding, "intents")

    def test_staged_v2_preserves_mixed_results_and_criteria_even_with_cli_metric_filter(self):
        self.job["benchmarks"][0]["primary_score"]["lower_is_better"] = True
        self.job["results"]["benchmarks"][0]["test"].update({"pass": False, "threshold": 0.3})
        self.job["results"]["test"] = {"pass": True, "threshold": 0.6, "score": 0.72}
        ref = {"provider_id": "lighteval", "id": "arc:challenge"}
        self.job["benchmarks"].append(ref.copy())
        self.job["status"]["benchmarks"].append(dict(ref, status="completed", benchmark_index=1))
        self.job["results"]["benchmarks"].append(dict(ref, benchmark_index=1, metrics={"acc": 0.82}))
        output = self.convert("samples")
        self.assertEqual(output["schema"], "modelops-garak-benchmark-evidence/2")
        self.assertEqual(output["metrics"], [{"name": "samples", "value": 8}])
        self.assertEqual(output["selected_criterion"], {"metric": "rate", "score": 0.4, "threshold": 0.3, "lower_is_better": True})
        self.assertEqual(output["evaluation_criterion"], {"score": 0.72, "threshold": 0.6})
        self.assertEqual(output["benchmark_verdict"], "failed")
        self.assertEqual(output["evaluation_verdict"], "passed")
        self.assertEqual(output["failed_benchmarks"], [{"provider_id": "garak", "benchmark_id": "quality"}])
        self.assertEqual(output["companion_results"], [{"provider_id": "lighteval", "benchmark_id": "arc:challenge",
                                                       "metrics": [{"name": "acc", "value": 0.82}]}])
        del self.job["benchmarks"]
        self.job["collection"] = {"id": "standard-suite"}
        again = self.convert("samples")
        self.assertNotIn("lower_is_better", again["selected_criterion"])
        self.assertEqual(again["failed_benchmarks"], output["failed_benchmarks"])
        self.job["results"]["benchmarks"].pop()
        with self.assertRaises(ValueError):
            self.convert("samples")

    def test_declared_selected_and_overall_thresholds_require_matching_returned_tests(self):
        selected = self.job["results"]["benchmarks"][0]
        self.job["benchmarks"][0]["pass_criteria"] = {"threshold": 0.3}
        # Historical score-only return, but this job explicitly requested a verdict.
        with self.assertRaisesRegex(ValueError, "Missing verdict"):
            self.convert()
        selected["test"].update({"pass": False, "threshold": 0.4})
        with self.assertRaisesRegex(ValueError, "differs"):
            self.convert()
        selected["test"]["threshold"] = 0.30000001192  # recorded float32
        self.job["pass_criteria"] = {"threshold": 0}
        with self.assertRaisesRegex(ValueError, "Missing verdict"):
            self.convert()
        self.job["results"]["test"] = {"pass": True, "score": 0.6, "threshold": 0.1}
        with self.assertRaisesRegex(ValueError, "differs"):
            self.convert()
        self.job["results"]["test"]["threshold"] = 0
        self.assertEqual(self.convert()["evaluation_criterion"], {"score": 0.6, "threshold": 0})
        self.job["pass_criteria"] = {"threshold": True}
        with self.assertRaisesRegex(ValueError, "finite threshold"):
            self.convert()

    def test_sparse_scored_collection_override_corresponds_to_resolved_member(self):
        self.job.pop("benchmarks")
        ref = {"provider_id": "lighteval", "id": "arc:challenge"}
        # First and only override corresponds to member index 1.
        self.job["collection"] = {"id": "release", "benchmarks": [
            {**ref, "primary_score": {"metric": "acc"}, "pass_criteria": {"threshold": 0}}]}
        self.job["status"]["benchmarks"].append(dict(ref, benchmark_index=1, status="completed"))
        member = dict(ref, benchmark_index=1, metrics={"acc": 0.8})
        self.job["results"]["benchmarks"].insert(0, member)
        for live in (False, True):
            with self.subTest(live=live):
                member.pop("test", None)
                with self.assertRaisesRegex(ValueError, "Missing verdict"):
                    exporter.normalize(*self.files(), "quality", live=live)
                member["test"] = {"pass": True, "primary_score": 0.8, "primary_score_metric": "acc", "threshold": 0.5}
                with self.assertRaisesRegex(ValueError, "differs"):
                    exporter.normalize(*self.files(), "quality", live=live)
                member["test"]["threshold"] = 0
                output = exporter.normalize(*self.files(), "quality", live=live)
                self.assertEqual(output["companion_results"][0]["metrics"], [{"name": "acc", "value": 0.8}])
                self.assertNotIn("benchmark_verdict", output)

    def test_incomplete_verdicts_and_thresholds_fail_closed(self):
        benchmark = self.job["results"]["benchmarks"][0]
        for test in ({"pass": True}, {"threshold": 0.1}, {"pass": 1, "threshold": 0.5},
                     {"pass": False, "threshold": "0.1"}):
            with self.subTest(criterion=test):
                benchmark["test"] = {"primary_score_metric": "rate", "primary_score": 0.4, **test}
                with self.assertRaises(ValueError):
                    self.convert()
        benchmark.pop("test")
        for test in ({"pass": False}, {"threshold": 0}, {"pass": False, "score": 0}, {"pass": True, "score": True, "threshold": 0}):
            with self.subTest(overall=test):
                self.job["results"]["test"] = test
                with self.assertRaises(ValueError):
                    self.convert()

    def test_invalid_metrics_and_score_disagreement(self):
        result = self.job["results"]["benchmarks"][0]
        for value in [True, "3.5", {"sample": 2}, [], None, float("inf"), 2**60]:
            with self.subTest(value=value):
                result["metrics"]["bad"] = value
                with self.assertRaises(ValueError):
                    self.convert("bad")
        with self.assertRaises(ValueError):
            self.convert("samples", "samples")
        result["test"]["primary_score"] = 0.75
        with self.assertRaisesRegex(ValueError, "disagrees"):
            self.convert()
        result["test"].update(primary_score=8, primary_score_metric="samples")
        with self.assertRaisesRegex(ValueError, "different primary"):
            self.convert()

    def test_json_cli_and_failure_output(self):
        with tempfile.TemporaryDirectory() as work:
            job_file, binding_file = [Path(work) / name for name in ("job.json", "binding.json")]
            raw, binding = self.files()
            job_file.write_bytes(raw)
            binding_file.write_bytes(binding)
            cmd = [sys.executable, "-S", str(HELPERS / "normalize_evalhub_result.py"), "--job", str(job_file),
                   "--binding", str(binding_file), "--benchmark", "quality", "--metric", "samples"]
            ok = subprocess.run(cmd, capture_output=True, check=True)
            self.assertEqual(json.loads(ok.stdout), self.convert("samples"))
            job_file.write_bytes(raw + b" ")
            invalid = subprocess.run(cmd, capture_output=True)
            self.assertNotEqual(invalid.returncode, 0)
            self.assertEqual(invalid.stdout, b"")
            self.assertIn(b"hash", invalid.stderr)


if __name__ == "__main__":
    unittest.main()
