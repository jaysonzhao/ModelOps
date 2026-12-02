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
