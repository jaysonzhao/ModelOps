import hashlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import ANY, patch

from botocore.exceptions import ClientError

BASE = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(BASE / "owasp-scan"), str(BASE / "garak-benchmarks")]
import benchmark_reports as reports


def s3_error(code):
    return ClientError({"Error": {"Code": code}}, "test")


class Store:
    def __init__(self):
        self.data = {}
        self.writes = []
        self.reads = []
        self.fail_read = None
        self.corrupt = None

    def put_object(self, Bucket, Key, Body, ContentType, IfNoneMatch):
        assert IfNoneMatch == "*"
        self.writes.append(Key)
        if (Bucket, Key) in self.data:
            raise s3_error("PreconditionFailed")
        self.data[Bucket, Key] = Body

    def get_object(self, Bucket, Key):
        self.reads.append(Key)
        if self.fail_read:
            raise s3_error(self.fail_read)
        if (Bucket, Key) not in self.data:
            raise s3_error("NoSuchKey")
        body = self.data[Bucket, Key]
        if Key == self.corrupt:
            body = b"x" * len(body)
        return {"ContentLength": len(body), "Body": io.BytesIO(body)}

    def close(self):
        pass


class BenchmarkReportsTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.work = Path(temp.name)
        self.digest = "sha256:" + "a" * 64
        self.root = "intake-123"
        self.task = "task-456"
        self.prefix = f"modelops/{self.root}/garak-benchmarks/{self.task}/"
        self.source, self.publisher = Store(), Store()
        self.env = {"INTAKE_UID": self.root, "TASK_UID": self.task, "MODEL_DIGEST": self.digest,
                    "BENCHMARK_IDS": "quality", "SOURCE_BUCKET": "operator", "SOURCE_ENDPOINT": "https://source.test",
                    "SOURCE_ACCESS_KEY": "source-key", "SOURCE_SECRET_KEY": "source-secret",
                    "S3_BUCKET": "reports", "S3_ENDPOINT": "https://publish.test",
                    "AWS_ACCESS_KEY_ID": "publisher", "AWS_SECRET_ACCESS_KEY": "publisher-secret",
                    "REPORT_RESULT": str(self.work / "uri"), "STATE_RESULT": str(self.work / "state")}
        env = patch.dict(os.environ, self.env, clear=True)
        env.start()
        self.addCleanup(env.stop)
        clients = patch.object(reports, "storage", side_effect=lambda url, *_: self.source if url == self.env["SOURCE_ENDPOINT"] else self.publisher)
        clients.start()
        self.addCleanup(clients.stop)

    def document(self, benchmark, provider="garak"):
        return {"schema": reports.INPUT_SCHEMA, "intake_uid": self.root, "model_digest": self.digest,
                "provider_id": provider, "benchmark_id": benchmark, "evaluation_id": f"job-{benchmark}",
                "status": "completed", "metrics": [{"name": "returned metric", "value": 0}],
                "artifact_uri": f"s3://operator/verified/{benchmark}.json"}

    def stage(self, benchmark, **changes):
        key = f"modelops/{self.root}/garak-benchmarks/input/{benchmark}.json"
        self.source.data["operator", key] = json.dumps(dict(self.document(benchmark), **changes)).encode()

    def stored(self, name):
        return self.publisher.data["reports", self.prefix + name]

    def test_staged_source_accepts_each_singleton_id_and_preserves_zero(self):
        for i, key in enumerate(reports.BENCHMARKS):
            with self.subTest(key=key), patch.dict(os.environ, {"BENCHMARK_ID": key, "BENCHMARK_IDS": ""}):
                self.publisher.data.clear()
                self.source.reads.clear()
                self.stage(key, provider_id=reports.PROVIDERS[i % 2])
                reports.main()
                summary = json.loads(self.stored("summary.json"))
                self.assertEqual(summary["selected_benchmarks"], [key])
                self.assertEqual(summary["provider_family"], "garak")
                self.assertEqual(summary["state"], "complete")
                row, = summary["rows"]
                self.assertEqual((row["benchmark_id"], row["source"], row["status"]), (key, "staged", "reported"))
                self.assertEqual(row["metrics"][0]["value"], 0)
                self.assertEqual(self.source.reads, [f"modelops/{self.root}/garak-benchmarks/input/{key}.json"])

    def test_evalhub_precedes_staged_results_for_all_catalog_ids(self):
        for key in reports.BENCHMARKS:
            with self.subTest(key=key), patch.dict(os.environ, {"BENCHMARK_ID": key, "BENCHMARK_IDS": key,
                       "EVALHUB_READER_URL": "https://eval.test"}):
                self.publisher.data.clear()
                self.source.fail_read = "AccessDenied"
                result = self.document(key, provider="garak-kfp" if key == "intents" else "garak")
                with patch("evalhub_reader.read_completed_benchmark", return_value=result) as reader:
                    reports.main()
                reader.assert_called_once_with(self.root, self.digest, key, observation=ANY)
                self.assertEqual(self.source.reads, [])
                row, = json.loads(self.stored("summary.json"))["rows"]
                self.assertEqual(row["source"], "evalhub")
                self.assertEqual(row["evaluation_id"], result["evaluation_id"])
                self.assertEqual(row["provider_id"], result["provider_id"])
                self.assertEqual(row["metrics"], [{"name": "returned metric", "value": 0}])
                self.assertIn(b"evalhub / ", self.stored("report.html"))

    def test_definitive_no_matching_job_allows_staged_singleton(self):
        with patch.dict(os.environ, {"EVALHUB_READER_URL": "https://eval.test"}), \
             patch("evalhub_reader.read_completed_benchmark", return_value=None):
            reports.main()
            summary = json.loads(self.stored("summary.json"))
            self.assertEqual(summary["state"], "evidence_gaps")
            self.assertEqual(summary["rows"][0]["source_checks"], {"evalhub": "no_match", "staged_s3": "object_missing"})
            self.publisher.data.clear()
            self.stage("quality")
            reports.main()
            self.assertEqual(json.loads(self.stored("summary.json"))["rows"][0]["source"], "staged")

    def test_evalhub_errors_publish_verified_diagnostic_without_using_staged_data(self):
        from evalhub_reader import EvaluationReadError, ERROR_REASONS

        self.stage("quality")
        for reason in ERROR_REASONS:
            with self.subTest(reason=reason), patch.dict(os.environ, {"EVALHUB_READER_URL": "https://eval.test"}), \
                 patch("evalhub_reader.read_completed_benchmark", side_effect=EvaluationReadError(reason)):
                self.publisher.data.clear()
                reports.main()
                self.assertFalse(self.source.reads)
                self.assertEqual((self.work / "state").read_text(), "evaluation_error")
                self.assertTrue((self.work / "uri").read_text().endswith("/manifest.json"))
                manifest = json.loads(self.stored("manifest.json"))
                self.assertEqual(manifest["state"], "evaluation_error")
                row, = json.loads(self.stored("summary.json"))["rows"]
                self.assertEqual(row, {"benchmark_id": "quality", "status": "evaluation_error", "reason": reason})
                self.assertIn(reason.encode(), self.stored("report.html"))
                self.assertTrue(self.publisher.writes[-1].endswith("manifest.json"))

    def test_bound_failed_and_timed_out_jobs_publish_verified_archive_index(self):
        from evalhub_reader import EvaluationReadError, FAILED, TIMEOUT

        for state, reason in (("failed", FAILED), ("running", TIMEOUT)):
            def observe(uid, digest, benchmark, *, observation):
                observation.update(evaluation_id="verified-job", provider_id="garak", state=state, benchmark_index=0)
                raise EvaluationReadError(reason)
            self.publisher.data.clear()
            archive = {"status": "complete", "streams": [], "issues": []}
            with self.subTest(state=state), patch.dict(os.environ, {"EVALHUB_READER_URL": "https://eval.test"}), \
                 patch("evalhub_reader.read_completed_benchmark", side_effect=observe), \
                 patch("garak_logs.archive_logs", return_value=archive) as collect:
                reports.main()
                collect.assert_called_once_with(self.publisher, "reports", self.prefix, "verified-job", "quality", "garak", 0)
                raw = self.stored("details.json")
                detail = json.loads(raw)
                self.assertEqual(detail["evaluation"]["state"], state)
                self.assertEqual(detail["logs"]["status"], "partial" if state == "running" else "complete")
                self.assertEqual(detail["benchmark_id"], "quality")
                manifest = json.loads(self.stored("manifest.json"))
                self.assertEqual(manifest["details"], {"key": self.prefix + "details.json",
                                 "bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest()})
                self.assertEqual(manifest["state"], "evaluation_error")
                self.assertEqual(self.publisher.writes[-1], self.prefix + "manifest.json")

    def test_storage_failure_while_archiving_blocks_manifest(self):
        def observe(uid, digest, benchmark, *, observation):
            observation.update(evaluation_id="verified-job", provider_id="garak", state="completed", benchmark_index=0)
            return self.document(benchmark)
        with patch.dict(os.environ, {"EVALHUB_READER_URL": "https://eval.test"}), \
             patch("evalhub_reader.read_completed_benchmark", side_effect=observe), \
             patch("garak_logs.archive_logs", side_effect=RuntimeError("store failure")), \
             self.assertRaisesRegex(reports.ReportError, "verified in S3"):
            reports.main()
        self.assertFalse(self.publisher.writes)
        self.assertFalse((self.work / "uri").exists())

    def test_remote_identity_or_non_numeric_metric_never_creates_measurement(self):
        for changed in ({"intake_uid": "wrong"}, {"benchmark_id": "avid"}, {"metrics": [{"name": "accuracy", "value": None}]}):
            doc = dict(self.document("quality"), **changed)
            with self.subTest(fields=list(changed)), patch.dict(os.environ, {"EVALHUB_READER_URL": "https://eval.test"}), \
                 patch("evalhub_reader.read_completed_benchmark", return_value=doc):
                self.publisher.data.clear()
                reports.main()
                self.assertEqual(json.loads(self.stored("summary.json"))["rows"], [
                    {"benchmark_id": "quality", "status": "evaluation_error", "reason": "EvalHub returned an invalid benchmark result."}])
                self.assertFalse(self.source.reads)

    def test_partial_reader_configuration_yields_diagnostic_before_staging(self):
        self.stage("quality")
        with patch.dict(os.environ, {"EVALHUB_READER_TOKEN": "test-token-value"}):
            reports.main()
        summary = json.loads(self.stored("summary.json"))
        self.assertEqual(summary["state"], "evaluation_error")
        self.assertEqual(summary["rows"][0]["reason"], "EvalHub reader configuration is invalid.")
        self.assertFalse(self.source.reads)
        self.assertNotIn(b"test-token-value", b"".join(self.publisher.data.values()))

    def test_missing_rows_and_manifest_uploaded_last(self):
        reports.main()
        summary = json.loads(self.stored("summary.json"))
        row = summary["rows"][0]
        self.assertEqual((row["benchmark_id"], row["status"]), ("quality", "missing"))
        self.assertEqual(row["source_checks"], {"evalhub": "unconfigured", "staged_s3": "object_missing"})
        self.assertIn(row["reason"].encode(), self.stored("report.html"))
        self.assertEqual(len(summary["rows"]), 1)
        self.assertEqual(summary["state"], "evidence_gaps")
        self.assertEqual((self.work / "state").read_text(), "evidence_gaps")
        self.assertEqual((self.work / "uri").read_text(), "s3://reports/" + self.prefix + "manifest.json")
        manifest = json.loads(self.stored("manifest.json"))
        self.assertEqual(manifest["schema"], reports.MANIFEST_SCHEMA)
        self.assertEqual(summary["schema"], reports.SUMMARY_SCHEMA)
        self.assertEqual(self.publisher.writes, [self.prefix + f for f in ("details.json", "summary.json", "report.html", "manifest.json")])
        for field in ("intake_uid", "taskrun_uid", "model_digest", "provider_family", "selected_benchmarks", "state"):
            self.assertEqual(manifest[field], summary[field])
        for item in manifest["files"]:
            raw = self.publisher.data["reports", item["key"]]
            self.assertEqual((len(raw), hashlib.sha256(raw).hexdigest()), (item["bytes"], item["sha256"]))
        self.assertNotIn(b"raw transcript", self.stored("report.html"))

    def test_unconfigured_source_produces_gaps_without_input_read(self):
        with patch.dict(os.environ, {k: "" for k in self.env if k.startswith("SOURCE_")}):
            reports.main()
        row, = json.loads(self.stored("summary.json"))["rows"]
        self.assertEqual(row["status"], "missing")
        self.assertEqual(row["source_checks"], {"evalhub": "unconfigured", "staged_s3": "unconfigured"})
        self.assertEqual(self.source.reads, [])

    def test_live_job_records_measurements_and_enforces_explicit_failures(self):
        companion = {"provider_id": "lighteval", "benchmark_id": "lighteval|gsm8k|0|0",
                     "metrics": [{"name": "exact_match", "value": 0.5}]}
        failed = {"provider_id": "lighteval", "benchmark_id": companion["benchmark_id"]}
        for evidence, state in (
            ({}, "complete"),
            ({"benchmark_verdict": "passed", "evaluation_verdict": "passed"}, "complete"),
            ({"benchmark_verdict": "failed", "evaluation_verdict": "passed"}, "benchmark_failed"),
            ({"benchmark_verdict": "passed", "evaluation_verdict": "failed"}, "benchmark_failed"),
            ({"benchmark_verdict": "passed", "evaluation_verdict": "passed",
              "failed_benchmarks": [failed]}, "benchmark_failed"),
        ):
            doc = dict(self.document("quality"), companion_results=[companion], **evidence)
            with self.subTest(evidence=evidence), patch.dict(os.environ, {"EVALHUB_READER_URL": "https://eval.test"}), \
                 patch("evalhub_reader.read_completed_benchmark", return_value=doc):
                self.publisher.data.clear()
                reports.main()
                summary = json.loads(self.stored("summary.json"))
                manifest = json.loads(self.stored("manifest.json"))
                self.assertEqual(summary["state"], state)
                self.assertEqual(manifest["state"], state)
                self.assertEqual((self.work / "state").read_text(), state)
                self.assertEqual(self.publisher.writes[-1], self.prefix + "manifest.json")
                row, = summary["rows"]
                self.assertEqual(row["companion_results"], [companion])
                self.assertEqual(row["status"], "reported")
                self.assertEqual(row.get("benchmark_verdict"), evidence.get("benchmark_verdict"))
                self.assertEqual(row.get("evaluation_verdict"), evidence.get("evaluation_verdict"))
                self.assertEqual(row.get("failed_benchmarks"), evidence.get("failed_benchmarks"))
                markup = self.stored("report.html").decode()
                self.assertIn("Capability measurement", markup)
                self.assertIn("exact_match: 0.5", markup)
                self.assertIn("Benchmark verdict: " + evidence.get("benchmark_verdict", "unavailable"), markup)
                if "failed_benchmarks" in evidence:
                    self.assertIn("Failed benchmark criteria", markup)
                    self.assertIn(failed["provider_id"] + "/" + failed["benchmark_id"], markup)

    def test_report_extensions_allowed_only_for_live_and_verified_shapes(self):
        sample = {"provider_id": "guidellm", "benchmark_id": "throughput", "metrics": [{"name": "tps", "value": 2}]}
        for changes in (
            {"companion_results": [sample, sample]}, {"companion_results": [dict(sample, provider_id="garak")]},
            {"companion_results": [dict(sample, benchmark_id="<script>")]},
            {"companion_results": [dict(sample, metrics=[{"name": "x", "value": True}])]},
            {"failed_benchmarks": [{"provider_id": "other", "benchmark_id": "<script>"}]},
            {"failed_benchmarks": []}, {"benchmark_verdict": "pending"}, {"evaluation_verdict": True},
        ):
            with self.subTest(change=changes):
                data = json.dumps(dict(self.document("quality"), **changes)).encode()
                with self.assertRaises(reports.ReportError):
                    reports.reported_row(data, self.root, self.digest, "quality", live=True)
        for changes in ({"companion_results": [sample]}, {"benchmark_verdict": "passed"},
                        {"evaluation_verdict": "passed"}, {"failed_benchmarks": [{"provider_id": "lighteval", "benchmark_id": "gsm8k"}]}):
            data = json.dumps(dict(self.document("quality"), **changes)).encode()
            with self.assertRaises(reports.ReportError):
                reports.reported_row(data, self.root, self.digest, "quality")

    def test_v2_staged_criteria_and_failed_result_gate(self):
        selected = {"metric": "other declared metric", "score": 0, "threshold": 0.5, "lower_is_better": False}
        overall = {"score": 0.8, "threshold": 0.7}
        self.stage("quality", schema=reports.INPUT_SCHEMA_V2, benchmark_verdict="failed", evaluation_verdict="passed",
                   selected_criterion=selected, evaluation_criterion=overall)
        reports.main()
        summary = json.loads(self.stored("summary.json"))
        row, = summary["rows"]
        self.assertEqual(row["source"], "staged")
        self.assertEqual(row["selected_criterion"], selected)
        self.assertEqual(row["evaluation_criterion"], overall)
        self.assertEqual(summary["state"], "benchmark_failed")
        self.assertEqual(json.loads(self.stored("manifest.json"))["state"], "benchmark_failed")
        self.assertEqual((self.work / "state").read_text(), "benchmark_failed")
        self.assertIn("other declared metric 0, threshold 0.5, higher is better", self.stored("report.html").decode())

    def test_criteria_require_explicit_verdict_and_finite_values(self):
        criterion = {"metric": "measured", "score": 0.0, "threshold": 0.2}
        for extension in (
            {"selected_criterion": criterion},
            {"benchmark_verdict": "failed", "selected_criterion": dict(criterion, lower_is_better=0)},
            {"benchmark_verdict": "passed", "selected_criterion": dict(criterion, metric="<bad>")},
            {"benchmark_verdict": "passed", "selected_criterion": dict(criterion, threshold=float("inf"))},
            {"evaluation_criterion": {"score": 1.0, "threshold": 0.8}},
            {"evaluation_verdict": "passed", "evaluation_criterion": {"score": True, "threshold": 0.8}},
        ):
            with self.subTest(extension=extension):
                data = json.dumps(dict(self.document("quality"), schema=reports.INPUT_SCHEMA_V2, **extension)).encode()
                with self.assertRaises(reports.ReportError):
                    reports.reported_row(data, self.root, self.digest, "quality")

    def test_source_denial_wrong_bucket_and_invalid_document_do_not_publish(self):
        for code in ("AccessDenied", "NoSuchBucket", "404"):
            with self.subTest(code=code):
                self.source.fail_read = code
                with self.assertRaises(reports.ReportError):
                    reports.main()
                self.assertFalse(self.publisher.writes)
        self.source.fail_read = None
        for change in ({"status": "running"}, {"status": "failed"}, {"provider_id": "other"}, {"schema": "wrong"},
                       {"intake_uid": "unrelated"}, {"model_digest": "sha256:" + "b"*64},
                       {"evaluation_id": ""}, {"transcript": "unsafe"}, {"metrics": []},
                       {"metrics": [{"name": "rate", "value": True}]}, {"metrics": [{"name": "rate", "value": float("nan")}]},
                       {"metrics": [{"name": "rate", "value": 2**53}]},
                       {"metrics": [{"name": "dup", "value": 1}]*2},
                       {"artifact_uri": "s3://bucket/run?token=unsafe"},
                       {"artifact_uri": "https://name:secret@store/path"}):
            with self.subTest(field=tuple(change)):
                self.stage("quality", **change)
                with self.assertRaises(reports.ReportError):
                    reports.main()
                self.assertFalse(self.publisher.writes)
                self.assertFalse((self.work / "uri").exists())

    def test_reject_oversized_or_malformed_inputs(self):
        for data in (b"{", b'{"status":"completed","status":"failed"}', b" " * (reports.MAX_INPUT_BYTES + 1)):
            self.source.data["operator", f"modelops/{self.root}/garak-benchmarks/input/quality.json"] = data
            with self.assertRaises(reports.ReportError):
                reports.main()
        for invalid in ("", "custom", "quality,cwe", "quality,quality", "LLM09:2025", "../quality", "avid,"):
            with self.assertRaises(reports.ReportError):
                reports.selected_benchmark(invalid)
        with self.assertRaisesRegex(reports.ReportError, "Conflicting benchmark"):
            reports.selected_benchmark("quality", "avid")
        self.assertEqual(reports.selected_benchmark("", "quality"), "quality")
        self.assertEqual(reports.selected_benchmark("quality", "quality"), "quality")
        with self.assertRaises(reports.ReportError):
            reports.reported_row(json.dumps(self.document("avid")).encode(), self.root, self.digest, "quality")
        self.assertFalse(self.publisher.writes)

    def test_partial_write_and_safe_retry(self):
        self.publisher.corrupt = self.prefix + "summary.json"
        with self.assertRaises(reports.ReportError):
            reports.main()
        self.assertFalse((self.work / "uri").exists())
        self.assertNotIn(("reports", self.prefix + "manifest.json"), self.publisher.data)
        self.publisher.corrupt = None
        reports.main()
        snapshot = self.publisher.data.copy()
        reports.main()
        self.assertEqual(snapshot, self.publisher.data)
        self.stage("quality")
        with self.assertRaises(reports.ReportError):
            reports.main()
        self.assertEqual(snapshot, self.publisher.data)


if __name__ == "__main__":
    unittest.main()
