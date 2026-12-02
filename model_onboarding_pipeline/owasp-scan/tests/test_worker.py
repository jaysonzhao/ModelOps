import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

base = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(base / "owasp-scan"), str(base / "results-ui"), str(base / "results-ui/tests")]
import runner
from test_owasp_view import BUCKET, PREFIX, SUMMARY, Storage, publication
import yaml


class Bucket(Storage):
    def upload_file(self, file, bucket, key):
        self.objects[bucket, key] = Path(file).read_bytes()


class WorkerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name)
        self.s3 = Bucket()
        _, self.summary = publication(self.s3)
        for local, key in [("owasp.report.jsonl", "native/owasp.report.jsonl"), (SUMMARY, SUMMARY)]:
            (self.work / local).write_bytes(self.s3.objects[BUCKET, PREFIX + key])
        self.s3.objects.clear()
        (self.work / "runner-status").write_text("ok")
        params = {"INTAKE_UID": "intake-123", "TASK_UID": "task-456", "S3_BUCKET": BUCKET,
                  "REPORT_RESULT": str(self.work / "uri"), "STATE_RESULT": str(self.work / "state"),
                  "COVERAGE_RESULT": str(self.work / "coverage"), "S3_ENDPOINT": "https://storage.test"}
        for context in [patch.dict(os.environ, params), patch("boto3.client", return_value=self.s3)]:
            context.start()
            self.addCleanup(context.stop)

    def test_publish_and_render_real_manifest(self):
        import owasp_view
        runner.publish(self.work)
        key = PREFIX + "manifest.json"
        self.assertEqual(list(self.s3.objects)[-1], (BUCKET, key))
        self.assertEqual((self.work / "uri").read_text(), "s3://" + BUCKET + "/" + key)
        data = owasp_view.committed_summary(self.s3, BUCKET, key, owasp_view.PATH.fullmatch(key))
        self.assertEqual(len(data["owaspRisks"]), 10)
        self.assertIn("2 / 100 · 2.0%", self.s3.objects[BUCKET, PREFIX + "report.html"].decode())

    def test_failed_upload_and_interruption(self):
        self.s3.get_object = Mock(return_value={"Body": io.BytesIO(b"altered")})
        with self.assertRaises(ValueError):
            runner.publish(self.work)
        self.assertFalse((self.work / "uri").exists())
        self.assertNotIn((BUCKET, PREFIX + "manifest.json"), self.s3.objects)
        (self.work / "runner-status").write_text("failed")
        with self.assertRaisesRegex(ValueError, "did not complete"):
            runner.publish(self.work)

    def test_partial_publishes_then_blocks_promotion(self):
        _, summary = publication(self.s3, 99)
        (self.work / SUMMARY).write_text(json.dumps(summary))
        with self.assertRaisesRegex(ValueError, "complete scoring"):
            runner.publish(self.work)
        self.assertEqual((self.work / "state").read_text(), "partially_scored")
        self.assertTrue((self.work / "uri").is_file())

    def test_controls_are_optional_and_scoped(self):
        path = self.work / "controls.json"
        digest = self.summary["model_digest"]
        self.assertEqual(runner.controls_for(path, "intake-123", digest), [])
        record = {"schema": "modelops-control-evidence/1", "intake_uid": "intake-123", "model_digest": digest,
                  "controls": self.summary["categories"][2]["control_evidence"]}
        record["controls"][0]["risk_id"] = "LLM03:2025"
        path.write_text(json.dumps(record))
        self.assertEqual(runner.controls_for(path, "intake-123", digest)[0]["id"], "provenance")
        with self.assertRaises(ValueError):
            runner.controls_for(path, "other", digest)
        with self.assertRaises(ValueError):
            runner.controls_for(path, "intake-123", "sha256:" + "2" * 64)

    def test_optional_pipeline_contract(self):
        pipeline = base / "model-intake-pipeline/pipeline"
        spec = yaml.safe_load((pipeline / "model-intake-pipeline.yaml").read_text())["spec"]
        params = {p["name"]: p for p in spec["params"]}
        tasks = {t["name"]:t for t in spec["tasks"]}
        task = tasks["garak-owasp-scan"]
        self.assertEqual(params["run-garak-owasp"]["default"], "false")
        self.assertEqual(task["when"], [
            {"input": "$(params.run-garak-owasp)", "operator": "in", "values": ["true"]},
            {"input": "$(params.run-garak-benchmarks)", "operator": "notin", "values": ["true"]},
        ])
        self.assertIn("openshift-qa-eval", task["runAfter"])
        self.assertIn("garak-owasp-scan", tasks["teardown-model"]["runAfter"])
        self.assertNotIn("$(tasks.garak-owasp-scan.results.", json.dumps(spec))
        self.assertEqual([tasks[t]["taskRef"]["name"] for t in ("security-scan","security-scan-guardrail")],
                         ["guardrail-eval","guardrail-eval"])
        impl = yaml.safe_load((pipeline / "garak-owasp-scan-task.yaml").read_text())["spec"]
        self.assertEqual({p["name"] for p in impl["params"]}, {p["name"] for p in task["params"]})
        self.assertNotIn("secretKeyRef", json.dumps(impl["steps"][0]))
        self.assertIn("secretKeyRef", json.dumps(impl["steps"][1]))


if __name__ == "__main__":
    unittest.main()
