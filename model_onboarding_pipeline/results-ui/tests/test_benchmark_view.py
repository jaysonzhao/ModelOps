import hashlib
from itertools import combinations
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import app as viewer
import benchmark_view
from test_owasp_view import Storage


class BenchmarkViewTests(unittest.TestCase):
    def setUp(self):
        self.store = Storage()
        self.bucket = viewer.S3_SECURITY_BUCKET
        self.prefix = "modelops/intake-123/garak-benchmarks/task-456/"
        self.api = viewer.app.test_client()
        storage = patch.object(viewer, "_s3_client", self.store)
        storage.start()
        self.addCleanup(storage.stop)

    def publication(self, scope, reported=(), change_summary=None, change_manifest=None):
        self.store.objects.clear()
        shared = {"intake_uid": "intake-123", "taskrun_uid": "task-456", "model_digest": "sha256:" + "7" * 64,
                  "provider_family": "garak", "selected_benchmarks": list(scope),
                  "state": "complete" if set(reported) == set(scope) else "evidence_gaps"}
        rows = []
        for name in scope:
            if name in reported:
                rows.append({"benchmark_id": name, "status": "reported", "evaluation_id": "job/234",
                             "provider_id": "garak-kfp" if name == "quality" else "garak",
                             "metrics": [{"name": "metric 1", "value": 0}, {"name": "metric (raw)", "value": 12.125}],
                             "artifact_uri": "s3://published-evidence/234"})
            else:
                rows.append({"benchmark_id": name, "status": "missing"})
        summary = dict(shared, schema=benchmark_view.REPORT, rows=rows)
        if change_summary:
            change_summary(summary)
        artifacts = {"summary.json": json.dumps(summary).encode(), "report.html": b"<p>Private rendering fixture</p>"}
        files = []
        for filename, raw in artifacts.items():
            key = self.prefix + filename
            self.store.objects[self.bucket, key] = raw
            files.append({"key": key, "bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest()})
        manifest = dict(shared, schema=benchmark_view.MANIFEST, files=files)
        if change_manifest:
            change_manifest(manifest)
        self.store.objects[self.bucket, self.prefix + "manifest.json"] = json.dumps(manifest).encode()

    def get(self, filename="manifest.json", bucket=None):
        return self.api.get("/data", query_string={"bucket": bucket or self.bucket, "file": self.prefix + filename})

    def detailed_publication(self, change=None):
        self.publication(["quality"], reported=["quality"], change_summary=lambda s: s["rows"][0].update(source="evalhub"))
        manifest_key = (self.bucket, self.prefix + "manifest.json")
        manifest = json.loads(self.store.objects[manifest_key])
        detail = {k: manifest[k] for k in ("intake_uid", "taskrun_uid", "model_digest")}
        archive_key = self.prefix + "logs/abcdef-123/adapter/current.log.gz"
        self.store.objects[self.bucket, archive_key] = b"private-container-log"
        detail.update(schema=benchmark_view.DETAILS, benchmark_id="quality", evaluation={
            "evaluation_id": "job/234", "provider_id": "garak-kfp", "state": "completed", "benchmark_index": 0,
            "created_at": "2026-12-03T14:23:06Z", "members": [{"provider_id": "garak-kfp", "benchmark_id": "quality",
            "benchmark_index": 0, "state": "completed", "phase": "completed"}],
            "metrics": [{"name": f"metric-{i}", "value": i} for i in range(40)],
            "probes": [{"name": "fixture.one", "fails": 0, "total": 75, "rate": 0}, {"name": "fixture.two", "rate": 0.1}],
            "private": "hidden-evaluation-field"},
            logs={"status": "partial", "streams": [{"key": archive_key, "pod": "job-123", "container": "adapter",
            "instance": "current", "bytes": 26, "sourceBytes": 709, "sha256": "a" * 64}],
            "issues": [{"reason": "unknown-private-text", "pod": "job-123"}]})
        if change:
            change(detail)
        raw = json.dumps(detail).encode()
        detail_key = self.prefix + "details.json"
        self.store.objects[self.bucket, detail_key] = raw
        manifest["details"] = {"key": detail_key, "bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest()}
        self.store.objects[manifest_key] = json.dumps(manifest).encode()
        return detail_key, archive_key

    def test_details_display_structured_measurements_and_private_object_locations(self):
        detail_key, archive_key = self.detailed_publication()
        with patch.object(self.store, "get_object", wraps=self.store.get_object) as reads:
            response = self.get()
            payload = response.json["benchmarkDetails"]
            self.assertIn(detail_key, [call.kwargs["Key"] for call in reads.call_args_list])
            self.assertNotIn(archive_key, [call.kwargs["Key"] for call in reads.call_args_list])
        self.assertEqual(response.status_code, 200)
        self.assertEqual(payload["evaluation"]["metrics"][-1], {"name": "metric-39", "value": 39})
        self.assertEqual(payload["evaluation"]["probes"][1], {"name": "fixture.two", "rate": 0.1})
        self.assertEqual(payload["evaluation"]["members"][0]["state"], "completed")
        self.assertEqual(payload["logs"]["streams"][0]["uri"], f"s3://{self.bucket}/{archive_key}")
        for hidden in ("unknown-private-text", "private-container-log", "hidden-evaluation-field"):
            self.assertNotIn(hidden, response.get_data(as_text=True))

    def test_private_log_and_details_paths_never_enter_the_generic_file_reader(self):
        detail_key, archive_key = self.detailed_publication()
        masquerade = self.prefix + "logs/misnamed.json"
        self.store.objects[self.bucket, masquerade] = b'{"private":"provider-log-content"}'
        with patch.object(self.store, "get_object", wraps=self.store.get_object) as reads:
            for key in (archive_key, detail_key, masquerade):
                for bucket in (self.bucket, viewer.S3_BUCKET_NAME, "other"):
                    result = self.api.get("/data", query_string={"file": key, "bucket": bucket})
                    self.assertEqual(result.status_code, 404)
            reads.assert_not_called()
            files = self.api.get("/api/files").json["files"]
            self.assertEqual([f["key"] for f in files], [self.prefix + "manifest.json"])
            self.assertNotIn(archive_key, [c.kwargs["Key"] for c in reads.call_args_list])
            self.assertNotIn(detail_key, [c.kwargs["Key"] for c in reads.call_args_list])
        self.publication(["quality"])
        self.assertIsNone(self.get().json["benchmarkDetails"])

    def test_details_binding_sizes_scope_metrics_and_archive_integrity(self):
        for change in [
            lambda d: d.update(benchmark_id="cwe"), lambda d: d.update(model_digest="sha256:"+"0"*64),
            lambda d: d["evaluation"].update(evaluation_id="another-job"),
            lambda d: d["evaluation"].update(state="arbitrary free text"),
            lambda d: d["evaluation"].update(probes=[{"name": "unknown", "fails": 3, "total": 1}]),
            lambda d: d["evaluation"].update(metrics=[{"name": "untrusted", "value": "private text"}]),
            lambda d: d["logs"]["streams"][0].update(key="other/namespace/private"),
            lambda d: d["logs"]["streams"][0].update(instance="previous"),
            lambda d: d["logs"]["streams"][0].update(sha256="<script>"),
            lambda d: d["logs"].update(status="complete"),
            lambda d: d["logs"]["issues"][0].update(pod="<secret>"),
            lambda d: d["evaluation"]["members"][0].update(phase="<secret>"),
        ]:
            self.detailed_publication(change)
            self.assertEqual(self.get().status_code, 400)
        detail_key, _ = self.detailed_publication()
        self.store.objects[self.bucket, detail_key] += b" "
        self.assertEqual(self.get().status_code, 400)
        manifest_key = (self.bucket, self.prefix + "manifest.json")
        manifest = json.loads(self.store.objects[manifest_key])
        manifest["details"]["key"] = "cross-run/private.json"
        self.store.objects[manifest_key] = json.dumps(manifest).encode()
        with patch.object(self.store, "get_object", wraps=self.store.get_object) as reads:
            self.assertEqual(self.get().status_code, 400)
            self.assertNotIn("cross-run/private.json", [c.kwargs["Key"] for c in reads.call_args_list])

    def test_nine_benchmark_choices_and_historical_subsets(self):
        count = 0
        for size in range(1, len(benchmark_view.BENCHMARKS) + 1):
            for scope in combinations(benchmark_view.BENCHMARKS, size):
                with self.subTest(scope=scope):
                    self.publication(scope, reported=scope)
                    result = self.get()
                    self.assertEqual(result.status_code, 200, result.json)
                    self.assertEqual(result.json["fileType"], "garak-benchmarks")
                    self.assertEqual([row["benchmark_id"] for row in result.json["benchmarkRows"]], list(scope))
                    self.assertNotIn("owaspRisks", result.json)
                    self.assertIsNone(result.json["passed"])
                    for row in result.json["benchmarkRows"]:
                        self.assertEqual(row["provider_id"], "garak-kfp" if row["benchmark_id"] == "quality" else "garak")
                        self.assertEqual([m["value"] for m in row["metrics"]], [0, 12.125])
                count += 1
        self.assertEqual(count, 511)

    def test_missing_results_have_no_scores_or_synthetic_denominator(self):
        self.publication(["avid", "quality"], reported=["quality"])
        for filename in ("manifest.json", "summary.json", "report.html"):
            response = self.get(filename)
            self.assertEqual(response.status_code, 200)
            missing, reported = response.json["benchmarkRows"]
            self.assertEqual(missing, {"benchmark_id": "avid", "status": "missing"})
            self.assertEqual(reported["evaluation_id"], "job/234")
            self.assertNotIn("Private rendering fixture", response.get_data(as_text=True))

    def test_single_provider_evaluation_and_staged_sources(self):
        for benchmark in benchmark_view.BENCHMARKS:
            for source in ("evalhub", "staged"):
                self.publication([benchmark], reported=[benchmark],
                                 change_summary=lambda s: s["rows"][0].update(source=source))
                row = self.get().json["benchmarkRows"][0]
                self.assertEqual((row["benchmark_id"], row["evaluation_id"], row["source"]), (benchmark, "job/234", source))
                self.assertEqual(row["metrics"][0]["value"], 0)
        self.publication(["intents"], reported=["intents"], change_summary=lambda s: s["rows"][0].update(source="user-html"))
        self.assertEqual(self.get().status_code, 400)

    def test_evaluation_diagnostic_cannot_display_scores_or_private_messages(self):
        def diagnostic(summary):
            summary.update(state="evaluation_error", rows=[{"benchmark_id": "intents", "status": "evaluation_error", "reason": reason}])
        for reason in (*benchmark_view.PUBLIC_ERRORS, "secret-response-content"):
            self.publication(["intents"], change_summary=diagnostic, change_manifest=lambda m: m.update(state="evaluation_error"))
            payload = self.get().json
            row = payload["benchmarkRows"][0]
            self.assertEqual(row["status"], "evaluation_error")
            self.assertNotIn("metrics", row)
            self.assertEqual(row["reason"], reason if reason in benchmark_view.PUBLIC_ERRORS else
                             "The selected evaluation result could not be verified.")
            self.assertNotIn("secret-response-content", str(payload))
        self.publication(["intents"], change_summary=diagnostic)
        self.assertEqual(self.get().status_code, 400)
        self.publication(["intents"], change_summary=lambda s: (diagnostic(s), s["rows"][0].update(metrics=[])),
                         change_manifest=lambda m: m.update(state="evaluation_error"))
        self.assertEqual(self.get().status_code, 400)

    def test_recognized_missing_source_checks_generate_public_explanation(self):
        for live in ("unconfigured", "no_match"):
            for staged in ("unconfigured", "object_missing"):
                checks = {"evalhub": live, "staged_s3": staged}
                self.publication(["quality"], change_summary=lambda s: s["rows"][0].update(
                    source_checks=checks, reason="private body"))
                row = self.get().json["benchmarkRows"][0]
                self.assertEqual(row["source_checks"], checks)
                self.assertIn("unconfigured" if live == "unconfigured" else "no job matching", row["reason"])
                self.assertIn("staged S3", row["reason"])
                self.assertNotIn("private body", row["reason"])
                self.assertNotIn("metrics", row)
        self.publication(["quality"], change_summary=lambda s: s["rows"][0].update(
            source_checks={"evalhub": "private data", "staged_s3": "unconfigured"}))
        self.assertEqual(self.get().status_code, 400)

    def test_job_and_selected_verdict_and_companion_measurements(self):
        companions = [
            {"provider_id": "lighteval", "benchmark_id": "arc_easy", "metrics": [{"name": "acc", "value": 0.81}]},
            {"provider_id": "guidellm", "benchmark_id": "latency", "metrics": [{"name": "p95_ms", "value": 72}]},
        ]
        failed = [{"provider_id": "lighteval", "benchmark_id": "hellaswag"}]
        for selected, overall, members, state in (
            ("passed", "passed", [], "complete"), ("passed", "failed", [], "benchmark_failed"),
            ("failed", "passed", [], "benchmark_failed"), ("passed", "passed", failed, "benchmark_failed")
        ):
            updates = {"source": "evalhub", "companion_results": companions,
                       "benchmark_verdict": selected, "evaluation_verdict": overall}
            if members:
                updates["failed_benchmarks"] = members
            def change(summary):
                summary["rows"][0].update(updates)
                summary["state"] = state
            self.publication(["cwe"], reported=["cwe"], change_summary=change, change_manifest=lambda m: m.update(state=state))
            response = self.get()
            self.assertEqual(response.status_code, 200, response.json)
            row = response.json["benchmarkRows"][0]
            self.assertEqual(row["companion_results"], companions)
            self.assertEqual(row["benchmark_verdict"], selected)
            self.assertEqual(row["evaluation_verdict"], overall)
            self.assertEqual(row.get("failed_benchmarks", []), members)
            self.assertEqual(row["metrics"][0], {"name": "metric 1", "value": 0})

    def test_selected_and_job_criteria_from_verified_sources(self):
        criterion = {"metric": "primary", "score": 0, "threshold": 0}
        overall = {"score": 0.8, "threshold": 0.6}
        for source in ("staged", "evalhub"):
            for direction in ({}, {"lower_is_better": True}, {"lower_is_better": False}):
                selected = dict(criterion, **direction)
                self.publication(["cwe"], reported=["cwe"], change_summary=lambda s: s["rows"][0].update(
                    source=source, benchmark_verdict="passed", selected_criterion=selected,
                    evaluation_verdict="passed", evaluation_criterion=overall))
                result = self.get()
                self.assertEqual(result.status_code, 200, result.json)
                row = result.json["benchmarkRows"][0]
                self.assertEqual(row["selected_criterion"], selected)
                self.assertEqual(row["evaluation_criterion"], overall)
                self.assertEqual(row["source"], source)

    def test_staged_export_preserves_other_members_and_promotion_block(self):
        companion = {"provider_id": "lighteval", "benchmark_id": "arc_easy", "metrics": [{"name": "acc", "value": 0.5}]}
        member = {"provider_id": "lighteval", "benchmark_id": "arc_easy"}
        def change(summary):
            summary["state"] = "benchmark_failed"
            summary["rows"][0].update(source="staged", companion_results=[companion], failed_benchmarks=[member])
        self.publication(["cwe"], reported=["cwe"], change_summary=change,
                         change_manifest=lambda m: m.update(state="benchmark_failed"))
        response = self.get()
        self.assertEqual(response.status_code, 200, response.json)
        row = response.json["benchmarkRows"][0]
        self.assertEqual(row["companion_results"], [companion])
        self.assertEqual(row["failed_benchmarks"], [member])
        self.assertNotIn("benchmark_verdict", row)

    def test_reject_inconsistent_and_untrusted_evalhub_fields(self):
        companion = {"provider_id": "guidellm", "benchmark_id": "latency", "metrics": [{"name": "p95", "value": 42}]}
        invalid = [
            {"benchmark_verdict": "failing"}, {"evaluation_verdict": "failed"},  # Manifest declared complete.
            {"benchmark_verdict": "passed", "source": "unverified"},
            {"evaluation_criterion": {"score": 1, "threshold": 0.5}},  # Missing verdict.
            {"evaluation_verdict": "passed", "evaluation_criterion": {"score": True, "threshold": 0.5}},
            {"evaluation_verdict": "passed", "evaluation_criterion": {"score": 1, "threshold": 0.5, "metric": "x"}},
            {"benchmark_verdict": "passed", "selected_criterion": {
                "metric": "metric 1", "score": 0, "threshold": 1, "lower_is_better": "true"}},
            {"companion_results": [dict(companion, provider_id="garak")]},
            {"companion_results": [dict(companion, benchmark_id="<script>")]},
            {"companion_results": [dict(companion, metrics=[{"name": "p95", "value": True}])]},
            {"companion_results": [companion, companion]},
            {"failed_benchmarks": [{"provider_id": "lighteval", "benchmark_id": "<script>"}]},
        ]
        for fields in invalid:
            self.publication(["quality"], reported=["quality"], change_summary=lambda s: s["rows"][0].update(
                {"source": "evalhub", **fields}))
            self.assertEqual(self.get().status_code, 400, fields)

    def test_only_committed_siblings_visible_in_security_bucket(self):
        self.publication(["cwe"])
        private = "native/report.jsonl"
        self.store.objects[self.bucket, self.prefix + private] = b"private transcripts"
        self.store.objects.update({(viewer.S3_BUCKET_NAME, key): raw for (_, key), raw in list(self.store.objects.items())})
        self.assertEqual([(f["fileType"], f["bucket"], f["key"]) for f in self.api.get("/api/files").json["files"]],
                         [("garak-benchmarks", self.bucket, self.prefix + "manifest.json")])
        for filename in (private, "unknown.json", "report.jsonl"):
            self.assertEqual(self.get(filename).status_code, 404)
        self.assertEqual(self.get(bucket=viewer.S3_BUCKET_NAME).status_code, 404)
        self.assertEqual(self.get(bucket="arbitrary-bucket").status_code, 404)
        del self.store.objects[self.bucket, self.prefix + "manifest.json"]
        self.assertEqual(self.api.get("/api/files").json["files"], [])
        self.assertEqual(self.get("report.html").status_code, 404)

    def test_reject_bad_metrics_evidence_scope_and_identity(self):
        cases = [
            lambda s: s.update(model_digest="sha256:" + "9" * 64),
            lambda s: s.update(rows=[]),
            lambda s: s.update(state="evidence_gaps"),
            lambda s: s["rows"][0].update(provider_id="another-provider"),
            lambda s: s["rows"][0].update(benchmark_id="quality"),
            lambda s: s["rows"][0].update(artifact_uri="https://test.invalid/a?token=private"),
            lambda s: s["rows"][0].update(metrics=[{"name": "metric", "value": True}]),
            lambda s: s["rows"][0].update(metrics=[{"name": "metric", "value": float("nan")}]),
            lambda s: s["rows"][0].update(metrics=[{"name": "metric", "value": 2**53}]),
            lambda s: s["rows"][0].update(status="missing"),
            lambda s: s["rows"][0]["metrics"].append(s["rows"][0]["metrics"][0]),
        ]
        for mutate in cases:
            self.publication(["avid"], reported=["avid"], change_summary=mutate)
            self.assertEqual(self.get().status_code, 400)
            self.assertEqual(self.api.get("/api/files").json["files"], [])
        for filename in ("summary.json", "report.html"):
            self.publication(["avid"], reported=["avid"])
            self.store.objects[self.bucket, self.prefix + filename] += b" "
            self.assertEqual(self.get().status_code, 400)
            self.assertEqual(self.api.get("/api/files").json["files"], [])
        for mutate in (lambda m: m["files"][0].update(key="private/cross-run.json"),
                       lambda m: m.update(intake_uid="another-intake"),
                       lambda m: m.update(files=[m["files"][0], m["files"][0]])):
            self.publication(["avid"], reported=["avid"], change_manifest=mutate)
            self.assertEqual(self.get().status_code, 400)
            self.assertEqual(self.api.get("/api/files").json["files"], [])
        self.publication(["avid"], reported=["avid"])
        manifest_key = (self.bucket, self.prefix + "manifest.json")
        original = self.store.objects[manifest_key]
        for data in (b'{"intake_uid":"ambiguous",' + original[1:], b"[" * 2000 + b"]" * 2000):
            self.store.objects[manifest_key] = data
            self.assertEqual(self.get().status_code, 400)
            self.assertEqual(self.api.get("/api/files").json["files"], [])


if __name__ == "__main__":
    unittest.main()
