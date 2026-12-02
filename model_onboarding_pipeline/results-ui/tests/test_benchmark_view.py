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

    def test_five_benchmark_choices_and_every_subset(self):
        count = 0
        for size in range(1, 6):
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
        self.assertEqual(count, 31)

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
