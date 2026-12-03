import os
import subprocess
import unittest
from pathlib import Path

import yaml


PIPELINE = Path(__file__).resolve().parents[2] / "model-intake-pipeline/pipeline"


class BenchmarkReportWiringTests(unittest.TestCase):
    def setUp(self):
        pipeline = yaml.safe_load((PIPELINE / "model-intake-pipeline.yaml").read_text())["spec"]
        self.defaults = {p["name"]: p.get("default") for p in pipeline["params"]}
        self.nodes = {t["name"]: t for t in pipeline["tasks"]}
        self.task = yaml.safe_load((PIPELINE / "garak-benchmark-reports-task.yaml").read_text())["spec"]
        self.submitter_doc = yaml.safe_load((PIPELINE / "submit-garak-benchmark-task.yaml").read_text())
        self.submitter = self.submitter_doc["spec"]

    def test_report_selection_has_precedence_and_both_paths_default_off(self):
        self.assertEqual(self.defaults["run-garak-benchmarks"], "false")
        self.assertEqual(self.defaults["garak-benchmark-id"], "")
        self.assertEqual(self.defaults["garak-benchmark-ids"], "")
        for old, new, enabled in [
            ("false", "false", []), ("true", "false", ["garak-owasp-scan"]),
            ("false", "true", ["submit-garak-benchmark", "garak-benchmark-reports"]),
            ("true", "true", ["submit-garak-benchmark", "garak-benchmark-reports"]),
        ]:
            inputs = {"$(params.run-garak-benchmarks)": new, "$(params.run-garak-owasp)": old}
            selected = []
            for task_name in ("garak-owasp-scan", "submit-garak-benchmark", "garak-benchmark-reports"):
                matches = []
                for rule in self.nodes[task_name]["when"]:
                    self.assertIn(rule["operator"], {"in", "notin"})
                    matches.append((inputs[rule["input"]] in rule["values"]) == (rule["operator"] == "in"))
                if all(matches):
                    selected.append(task_name)
            with self.subTest(old=old, new=new):
                self.assertEqual(selected, enabled)

    def test_ordering_and_run_identity(self):
        node = self.nodes["garak-benchmark-reports"]
        self.assertEqual(node["taskRef"]["name"], "garak-benchmark-reports")
        self.assertEqual(node["runAfter"], ["openshift-qa-eval", "submit-garak-benchmark"])
        self.assertEqual(node["timeout"], "5h15m0s")
        submit = self.nodes["submit-garak-benchmark"]
        self.assertEqual(submit["taskRef"]["name"], "submit-garak-benchmark")
        self.assertEqual(submit["runAfter"], ["openshift-qa-eval"])
        self.assertEqual(submit["onError"], "continue")
        self.assertEqual(submit["when"], node["when"])
        submit_params = {p["name"]: p["value"] for p in submit["params"]}
        self.assertEqual(submit_params["intake-uid"], "$(context.pipelineRun.uid)")
        self.assertEqual(submit_params["model-digest"], "$(tasks.prepare-modelcar.results.internal-modelcar-digest)")
        self.assertEqual(submit_params["benchmark-id"], "$(params.garak-benchmark-id)")
        self.assertEqual(submit_params["target-namespace"], "$(params.target-namespace)")
        self.assertIn("$(params.model-name)-predictor.$(params.target-namespace)", submit_params["target"])
        self.assertEqual(self.submitter_doc["metadata"]["name"], "submit-garak-benchmark")
        producer_param_names = {p["name"] for p in self.submitter["params"]}
        self.assertEqual(producer_param_names, {"intake-uid", "model-digest", "benchmark-id", "benchmark-ids",
                                                  "model-name", "target-namespace", "target"})
        producer_script = self.submitter["steps"][0]["script"]
        producer_env = {e["name"]: e.get("value") for e in self.submitter["steps"][0]["env"]}
        self.assertEqual(producer_env["BENCHMARK_ID"], "$(params.benchmark-id)")
        self.assertEqual(producer_env["BENCHMARK_IDS"], "$(params.benchmark-ids)")
        self.assertIn('"probes": "lmrc.Profanity"', producer_script)
        self.assertIn('"timeout_seconds": 900', producer_script)
        self.assertIn("garak-benchmark-reports", self.nodes["teardown-model"]["runAfter"])
        params = {p["name"]: p["value"] for p in node["params"]}
        self.assertEqual(set(params), {p["name"] for p in self.task["params"]})
        self.assertEqual(params["intake-uid"], "$(context.pipelineRun.uid)")
        self.assertEqual(params["model-digest"], "$(tasks.prepare-modelcar.results.internal-modelcar-digest)")
        self.assertEqual(params["benchmark-ids"], "$(params.garak-benchmark-ids)")
        self.assertEqual(params["benchmark-id"], "$(params.garak-benchmark-id)")
        self.assertEqual(set(params), {"intake-uid", "model-digest", "benchmark-id", "benchmark-ids"})
        task_defaults = {p["name"]: p.get("default") for p in self.task["params"]}
        self.assertEqual(task_defaults["benchmark-id"], "")
        self.assertEqual(task_defaults["benchmark-ids"], "")

    def test_promotion_gate_checks_one_verified_result_after_cleanup(self):
        gate = self.nodes["verify-garak-benchmark-result"]
        self.assertEqual(gate["when"], self.nodes["garak-benchmark-reports"]["when"])
        self.assertEqual(gate["runAfter"], ["publish-modelcar"])
        self.assertEqual(self.nodes["publish-modelcar"]["runAfter"], ["teardown-model"])
        handoff = self.nodes["create-promotion-handoff"]
        self.assertIn("publish-modelcar", handoff["runAfter"])
        self.assertIn("verify-garak-benchmark-result", handoff["runAfter"])
        self.assertEqual(self.defaults["garak-fail-on-criteria"], "false")
        self.assertEqual(gate["params"], [
            {"name": "scan-state", "value": "$(tasks.garak-benchmark-reports.results.scan-state)"},
            {"name": "garak-fail-on-criteria", "value": "$(params.garak-fail-on-criteria)"}
        ])
        gate_task = yaml.safe_load((PIPELINE / "verify-garak-benchmark-result-task.yaml").read_text())
        self.assertEqual(gate_task["metadata"]["name"], gate["taskRef"]["name"])
        step, = gate_task["spec"]["steps"]
        params = {p["name"]: p for p in gate_task["spec"]["params"]}
        self.assertEqual(params["garak-fail-on-criteria"]["default"], "false")
        self.assertEqual(step["env"], [{"name": "BENCHMARK_STATE", "value": "$(params.scan-state)"},
                                       {"name": "FAIL_ON_CRITERIA", "value": "$(params.garak-fail-on-criteria)"}])
        for state in ("complete", "evidence_gaps", "evaluation_error", "benchmark_failed", "", "unknown"):
            for policy in ("false", "true", "invalid"):
                with self.subTest(state=state, policy=policy):
                    result = subprocess.run(["sh", "-c", step["script"]],
                                            env=dict(os.environ, BENCHMARK_STATE=state, FAIL_ON_CRITERIA=policy),
                                            capture_output=True)
                    passed = policy in ("true", "false") and (state == "complete" or
                             (state == "benchmark_failed" and policy == "false"))
                    self.assertEqual(result.returncode == 0, passed)

    def test_import_only_step_isolated_from_publisher_destination(self):
        step, = self.task["steps"]
        self.assertEqual(step["name"], "import-reports")
        self.assertIn("exec python3 /opt/modelops/benchmark_reports.py", step["script"])
        bindings = {e["name"]: e for e in step["env"]}
        self.assertEqual(bindings["BENCHMARK_ID"]["value"], "$(params.benchmark-id)")
        self.assertEqual(bindings["BENCHMARK_IDS"]["value"], "$(params.benchmark-ids)")
        for suffix, key in (("URL", "url"), ("TOKEN", "token"), ("TENANT", "tenant"), ("OWNER", "owner"),
                            ("CA", "ca.crt"), ("POLL_TIMEOUT_SECONDS", "pollTimeoutSeconds")):
            self.assertEqual(bindings["EVALHUB_READER_" + suffix]["valueFrom"]["secretKeyRef"],
                             {"name": "modelops-garak-evalhub-reader", "key": key, "optional": True})
        for k in ("SOURCE_ENDPOINT", "SOURCE_BUCKET", "SOURCE_ACCESS_KEY", "SOURCE_SECRET_KEY", "SOURCE_SESSION_TOKEN"):
            self.assertEqual(bindings[k]["valueFrom"]["secretKeyRef"]["name"], "modelops-garak-benchmark-source")
        expected = {
            "S3_BUCKET": ("s3-creds", "S3_SECURITY_BUCKET", False),
            "S3_ENDPOINT": ("s3-creds", "S3_ENDPOINT_URL", True),
            "AWS_ACCESS_KEY_ID": ("scan-s3-credentials", "accessKeyId", False),
            "AWS_SECRET_ACCESS_KEY": ("scan-s3-credentials", "secretAccessKey", False),
            "AWS_SESSION_TOKEN": ("scan-s3-credentials", "sessionToken", True),
        }
        for env, (secret, key, optional) in expected.items():
            with self.subTest(env=env):
                ref = bindings[env]["valueFrom"]["secretKeyRef"]
                self.assertEqual((ref["name"], ref["key"], ref.get("optional", False)), (secret, key, optional))
        self.assertEqual(bindings["REPORT_RESULT"]["value"], "$(results.report-uri.path)")
        self.assertEqual(bindings["STATE_RESULT"]["value"], "$(results.scan-state.path)")
        self.assertEqual(bindings["TASK_UID"]["value"], "$(context.taskRun.uid)")


if __name__ == "__main__":
    unittest.main()
