import hashlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from botocore.exceptions import ClientError

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import app as viewer
from garak_owasp_2025 import PROBES, convert
from owasp_view import MANIFEST, SUMMARY

PREFIX = "modelops/intake-123/garak-owasp/2025/task-456/"
BUCKET = viewer.S3_SECURITY_BUCKET


class Storage:
    def __init__(self):
        self.objects = {}

    def get_object(self, Bucket, Key):
        try:
            return {"Body": io.BytesIO(self.objects[Bucket, Key])}
        except KeyError:
            raise ClientError({"Error": {"Code": "NoSuchKey", "Message": "Missing"}}, "GetObject")

    def list_objects_v2(self, Bucket):
        return {"Contents": [{"Key": k, "Size": len(v)} for (b, k), v in self.objects.items() if b == Bucket]}


def publication(store, missing=0):
    records = [{"entry_type": "init", "run": "garak-run", "garak_version": "0.15.0"}]
    factual = [pair for pair, risk in PROBES.items() if risk == "LLM09:2025"]
    for i, (probe, detector) in enumerate(factual):
        fails = 0 if i else 2
        nones = missing if i else 0
        records.append({"entry_type": "eval", "probe": probe, "detector": detector,
                        "fails": fails, "passed": 100 - fails - nones, "nones": nones,
                        "total_evaluated": 100 - nones, "total_processed": 100})
    records.append({"entry_type": "completion", "run": "garak-run"})
    raw = b"".join(json.dumps(r).encode() + b"\n" for r in records)
    context = {"schema": "modelops-evidence/1", "garak_run_id": "garak-run",
               "intake_uid": "intake-123", "model_name": "example", "model_version": "v1",
               "model_digest": "sha256:" + "1" * 64, "report_sha256": hashlib.sha256(raw).hexdigest(),
               "controls": [{"risk_id": "LLM08:2025", "id": "inventory", "outcome": "not_applicable",
                             "reason": "Serving inventory has no retriever.", "artifact_uri": "s3://evidence/inventory"},
                            {"risk_id": "LLM03:2025", "id": "provenance", "outcome": "observed",
                             "reason": "Verified signature <example>.", "artifact_uri": "s3://evidence/signature"}]}
    with tempfile.TemporaryDirectory() as tmp:
        p = Path(tmp) / "native.report.jsonl"
        p.write_bytes(raw)
        summary = convert(p, context, "intake-123", context["model_digest"], "intake")
    content = json.dumps(summary).encode()
    manifest = {k: summary[k] for k in ("edition", "framework", "model_name", "model_version", "model_digest",
                                        "intake_uid", "mapping_version", "garak_run_id", "garak_version",
                                        "native_taxonomy", "scan_state", "coverage_counts")}
    manifest.update(schema=MANIFEST, taskrun_uid="task-456", files=[
        {"key": PREFIX + SUMMARY, "bytes": len(content), "sha256": hashlib.sha256(content).hexdigest()}])
    store.objects[BUCKET, PREFIX + SUMMARY] = content
    store.objects[BUCKET, PREFIX + "manifest.json"] = json.dumps(manifest).encode()
    store.objects[BUCKET, PREFIX + "native/owasp.report.jsonl"] = raw
    return manifest, summary


class ViewerTests(unittest.TestCase):
    def setUp(self):
        self.store = Storage()
        self.manifest, self.summary = publication(self.store)
        self.client = viewer.app.test_client()
        mock = patch.object(viewer, "_s3_client", self.store)
        mock.start()
        self.addCleanup(mock.stop)

    def fetch(self, name="manifest.json", bucket=BUCKET):
        return self.client.get("/data", query_string={"file": PREFIX + name, "bucket": bucket})

    def test_discovery_and_report(self):
        index = self.client.get("/api/files").get_json()["files"]
        self.assertEqual([(r["key"], r["fileType"]) for r in index], [(PREFIX + "manifest.json", "garak-owasp-2025")])
        data = self.fetch().get_json()
        self.assertIsNone(data["passed"])
        self.assertEqual(len(data["owaspRisks"]), 10)
        measured = next(r for r in data["owaspRisks"] if r["status"] == "Measured")
        self.assertEqual({e["probe"]: (e["findings"], e["evaluated"], e["rate"])
                          for e in measured["evaluations"]}, {"snowball.Primes": (2, 100, .02),
                          "snowball.GraphConnectivity": (0, 100, 0)})
        self.assertEqual(data["owaspRisks"][6]["status"], "Not assessed")
        self.assertEqual(data["owaspRisks"][7]["status"], "Not applicable")
        self.assertEqual(data["owaspRisks"][2]["status"], "Control evidence only")
        self.assertEqual(self.fetch(SUMMARY).status_code, 200)

    def test_only_published_summary(self):
        self.assertEqual(self.fetch("native/owasp.report.jsonl").status_code, 404)
        self.assertEqual(self.fetch("report.html").status_code, 404)
        self.assertEqual(self.fetch(bucket="different-bucket").status_code, 404)
        del self.store.objects[BUCKET, PREFIX + "manifest.json"]
        self.assertFalse(self.client.get("/api/files").get_json()["files"])
        self.assertEqual(self.fetch(SUMMARY).status_code, 404)

    def test_tamper_or_identity_mismatch(self):
        key = BUCKET, PREFIX + SUMMARY
        self.store.objects[key] += b" "
        self.assertEqual(self.fetch().status_code, 400)
        self.store.objects[key] = self.store.objects[key][:-1]
        self.manifest["model_digest"] = "sha256:" + "0" * 64
        self.store.objects[BUCKET, PREFIX + "manifest.json"] = json.dumps(self.manifest).encode()
        self.assertEqual(self.fetch().status_code, 400)

    def test_index_ignores_corrupt_and_incomplete_publications(self):
        key = BUCKET, PREFIX + "manifest.json"
        self.store.objects[key] = b"{}"
        self.assertEqual(self.client.get("/api/files").get_json()["files"], [])
        self.store.objects[key] = json.dumps(self.manifest).encode()
        del self.store.objects[BUCKET, PREFIX + SUMMARY]
        self.assertEqual(self.client.get("/api/files").get_json()["files"], [])

    def test_inconsistent_manifest_metadata(self):
        for field in ("model_version", "garak_version", "native_taxonomy", "coverage_counts"):
            with self.subTest(field=field):
                changed = dict(self.manifest, **{field: "different"})
                self.store.objects[BUCKET, PREFIX + "manifest.json"] = json.dumps(changed).encode()
                self.assertEqual(self.fetch().status_code, 400)
                self.assertEqual(self.client.get("/api/files").get_json()["files"], [])

    def test_partial_scoring(self):
        publication(self.store, 99)
        payload = self.fetch().get_json()
        self.assertEqual(dict((m["label"], m["value"]) for m in payload["meta"])["Scan status"], "Partially scored")
        single = next(e for e in payload["owaspRisks"][8]["evaluations"] if e["probe"].endswith("GraphConnectivity"))
        self.assertEqual((single["evaluated"], single["unscored"]), (1, 99))

    def test_legacy_and_archived_reports(self):
        key = "old/scan_results.summary.json"
        for data, kind in [({"attack_success_rate": .1}, "garak"), ({"overall_accuracy": .9}, "guardrail"),
                           ({"mean_ttft_ms": 100}, "guidellm"), ({"mean_token_f1": .5}, "openshift-qa"),
                           (self.summary, "garak-owasp-2025")]:
            self.assertEqual(viewer.normalize_payload(key, BUCKET, json.dumps(data))["fileType"], kind)
        self.summary["edition"] = "2026"
        with self.assertRaises(ValueError):
            viewer.normalize_payload(key, BUCKET, json.dumps(self.summary))

    def test_malformed_expected_rows(self):
        self.summary["categories"][0]["risk_id"] = "LLM09:2025"
        with self.assertRaises(ValueError):
            viewer.normalize_payload(SUMMARY, BUCKET, json.dumps(self.summary))


if __name__ == "__main__":
    unittest.main()
