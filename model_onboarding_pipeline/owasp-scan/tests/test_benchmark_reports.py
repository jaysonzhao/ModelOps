import hashlib
import io
import itertools
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from botocore.exceptions import ClientError

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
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
                    "BENCHMARK_IDS": "cwe,quality", "SOURCE_BUCKET": "operator", "SOURCE_ENDPOINT": "https://source.test",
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

    def test_every_nonempty_selected_scope(self):
        for size in range(1, 6):
            for scope in itertools.combinations(reports.BENCHMARKS, size):
                with self.subTest(scope=scope), patch.dict(os.environ, {"BENCHMARK_IDS": ",".join(reversed(scope))}):
                    self.publisher.data.clear()
                    self.source.reads.clear()
                    for i, key in enumerate(scope):
                        self.stage(key, provider_id=reports.PROVIDERS[i % 2])
                    reports.main()
                    summary = json.loads(self.stored("summary.json"))
                    self.assertEqual([r["benchmark_id"] for r in summary["rows"]], list(scope))
                    self.assertEqual(summary["selected_benchmarks"], list(scope))
                    self.assertEqual(summary["provider_family"], "garak")
                    self.assertEqual(summary["state"], "complete")
                    self.assertTrue(all(r["status"] == "reported" and r["metrics"][0]["value"] == 0 for r in summary["rows"]))
                    self.assertEqual(self.source.reads, [f"modelops/{self.root}/garak-benchmarks/input/{b}.json" for b in scope])

    def test_missing_rows_and_manifest_uploaded_last(self):
        self.stage("cwe", provider_id="garak-kfp")
        reports.main()
        summary = json.loads(self.stored("summary.json"))
        self.assertEqual(summary["rows"][0], {"benchmark_id": "quality", "status": "missing"})
        self.assertEqual(summary["rows"][1]["provider_id"], "garak-kfp")
        self.assertEqual(summary["state"], "evidence_gaps")
        self.assertEqual((self.work / "state").read_text(), "evidence_gaps")
        self.assertEqual((self.work / "uri").read_text(), "s3://reports/" + self.prefix + "manifest.json")
        manifest = json.loads(self.stored("manifest.json"))
        self.assertEqual(manifest["schema"], reports.MANIFEST_SCHEMA)
        self.assertEqual(summary["schema"], reports.SUMMARY_SCHEMA)
        self.assertEqual(self.publisher.writes, [self.prefix + f for f in ("summary.json", "report.html", "manifest.json")])
        for field in ("intake_uid", "taskrun_uid", "model_digest", "provider_family", "selected_benchmarks", "state"):
            self.assertEqual(manifest[field], summary[field])
        for item in manifest["files"]:
            raw = self.publisher.data["reports", item["key"]]
            self.assertEqual((len(raw), hashlib.sha256(raw).hexdigest()), (item["bytes"], item["sha256"]))
        self.assertNotIn(b"raw transcript", self.stored("report.html"))

    def test_unconfigured_source_produces_gaps_without_input_read(self):
        with patch.dict(os.environ, {k: "" for k in self.env if k.startswith("SOURCE_")}):
            reports.main()
        self.assertEqual([r["status"] for r in json.loads(self.stored("summary.json"))["rows"]], ["missing", "missing"])
        self.assertEqual(self.source.reads, [])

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
        for invalid in ("", "custom", "quality,quality", "LLM09:2025", "../quality", "avid,"):
            with self.assertRaises(reports.ReportError):
                reports.selected_benchmarks(invalid)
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
