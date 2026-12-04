from html.parser import HTMLParser
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from werkzeug.datastructures import MultiDict

from app import create_app
from app.garak_profiles import GARAK_BENCHMARKS
from app.kubernetes import model_requests
from app.routes import intake


LEGACY_IDS = ("owasp_llm_top10", "avid", "intents", "quality", "cwe")
IDS = (
    "owasp_llm_top10", "avid", "avid_security", "avid_ethics", "avid_performance", "intents", "quality", "cwe", "quick",
)
MARKER = {"garak-benchmark-id-present": "true"}
ENABLED = {**MARKER, "run-garak-benchmarks": "true"}


class BenchmarkInputs(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.options = {}
        self.reading_select = False
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        name = attrs.get("name")
        if tag == "input" and name == "run-garak-benchmarks":
            self.toggle = attrs
        if tag == "input" and name == "garak-fail-on-criteria":
            self.policy = attrs
        if tag == "select":
            self.reading_select = name == "garak-benchmark-id"
            if self.reading_select:
                self.select = attrs
        if self.reading_select and tag == "option":
            self.options[attrs["value"]] = attrs

    def handle_endtag(self, tag):
        if tag == "select":
            self.reading_select = False


class OptInTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        folder = tempfile.TemporaryDirectory()
        cls.addClassCleanup(folder.cleanup)
        with patch.dict(os.environ, {"DB_PATH": str(Path(folder.name) / "intake.db")}), \
             patch("app.services.approval_service.DB_PATH", str(Path(folder.name) / "intake.db")):
            cls.app = create_app()

    def test_defaults_and_disabled_submission(self):
        client = self.app.test_client()
        html = client.get("/intake/llm-model/").get_data(as_text=True)
        form = BenchmarkInputs(html)
        self.assertEqual(tuple(form.options), ("", *IDS))
        self.assertNotIn("checked", form.toggle)
        self.assertNotIn("disabled", form.toggle)
        self.assertIn("disabled", form.select)
        self.assertIn("required", form.select)
        self.assertNotIn("multiple", form.select)
        self.assertTrue(all("selected" not in option for option in form.options.values()))
        self.assertNotIn("Select all", html)
        self.assertNotIn("checked", form.policy)
        self.assertIn("disabled", form.policy)
        self.assertIn("Import a Garak benchmark result", html)
        self.assertIn("Register the model evaluation in EvalHub", html)
        self.assertNotIn("LLM01:2025", html)
        self.assertNotIn('name="run-garak-owasp"', html)
        with patch.object(intake, "create_pipeline_run") as create, patch.object(intake, "resolve_evalhub_host", return_value=""):
            for selected in (None, "false", "TRUE", "on"):
                data = MARKER if selected is None else {**MARKER, "run-garak-benchmarks": selected}
                with self.subTest(selected=selected):
                    response = client.post("/intake/submit", data={**data, "garak-benchmark-ids": "avid,cwe"})
                    self.assertEqual(response.status_code, 302)
                    params = create.call_args.args[1]
                    self.assertEqual(params["run-garak-benchmarks"], "false")
                    self.assertEqual(params["garak-benchmark-id"], "")
                    self.assertNotIn("garak-benchmark-ids", params)
                    self.assertNotIn("run-garak-owasp", params)

    def test_every_benchmark_selection_reaches_the_root_pipelinerun(self):
        client = self.app.test_client()
        with patch.object(model_requests, "custom_api") as kube, patch.object(intake, "resolve_evalhub_host", return_value=""):
            create = kube.return_value.create_namespaced_custom_object
            for name in IDS:
                for field in ("garak-benchmark-id", "garak-benchmark-ids"):
                    with self.subTest(name=name, field=field):
                        self.assertEqual(client.post("/intake/submit", data={**ENABLED, field: name}).status_code, 302)
                        body = create.call_args.kwargs["body"]
                        self.assertEqual(body["spec"]["pipelineRef"]["name"], "model-intake-pipeline")
                        params = {item["name"]: item["value"] for item in body["spec"]["params"]}
                        self.assertEqual(params["run-garak-benchmarks"], "true")
                        self.assertEqual(params["garak-benchmark-id"], name)
                        self.assertEqual(params["garak-fail-on-criteria"], "false")
                        self.assertNotIn("garak-benchmark-ids", params)
                        self.assertNotIn("run-garak-owasp", params)
                        self.assertNotIn("security-s3-bucket", params)
            self.assertEqual(client.post("/intake/submit", data={
                **ENABLED, "garak-benchmark-id": "avid", "garak-benchmark-ids": "avid"
            }).status_code, 302)
            self.assertEqual(create.call_count, 2 * len(IDS) + 1)

    def test_strict_policy_reaches_pipelinerun_and_invalid_policy_is_rejected(self):
        client = self.app.test_client()
        with patch.object(model_requests, "custom_api") as kube, patch.object(intake, "resolve_evalhub_host", return_value=""):
            create = kube.return_value.create_namespaced_custom_object
            data = {**ENABLED, "garak-benchmark-id": "quality", "garak-fail-on-criteria": "true"}
            self.assertEqual(client.post("/intake/submit", data=data).status_code, 302)
            params = {p["name"]: p["value"] for p in create.call_args.kwargs["body"]["spec"]["params"]}
            self.assertEqual(params["garak-fail-on-criteria"], "true")
            for value in ("tru", ["true", "false"]):
                data["garak-fail-on-criteria"] = value
                self.assertEqual(client.post("/intake/submit", data=data).status_code, 400)
            self.assertEqual(create.call_count, 1)

    def test_empty_unknown_and_mixed_scopes_do_not_start_a_run(self):
        client = self.app.test_client()
        with patch.object(intake, "create_pipeline_run") as create:
            for extra in ({}, {"garak-benchmark-ids": "LLM03:2025"}, {"garak-benchmark-ids": "avid,factual"},
                          {"garak-benchmark-ids": "quality,unknown"}, {"garak-owasp-profiles": "factual"},
                          {"run-garak-owasp": "true", "garak-benchmark-ids": "cwe"}):
                with self.subTest(extra=extra):
                    response = client.post("/intake/submit", data={**ENABLED, **extra})
                    self.assertEqual(response.status_code, 400)
                    self.assertIn('data-start-step="2"', response.get_data(as_text=True))
            for data in ({"garak-benchmark-id":"avid,quality"}, {"garak-benchmark-ids":"avid,quality"},
                         {"garak-benchmark-id":"avid", "garak-benchmark-ids":"quality"},
                         {"garak-benchmark-id":["avid", "quality"]}, {"garak-benchmark-id":["avid", "avid"]}):
                with self.subTest(data=data):
                    sent = MultiDict(ENABLED)
                    for key, value in data.items():
                        sent.setlist(key, value if isinstance(value, list) else [value])
                    self.assertEqual(client.post("/intake/submit", data=sent).status_code, 400)
            create.assert_not_called()

    def test_valid_choices_survive_an_error_in_another_field(self):
        response = self.app.test_client().post("/intake/submit", data={
            **ENABLED, "model-id": "", "garak-benchmark-id": "cwe"
        })
        self.assertEqual(response.status_code, 400)
        form = BenchmarkInputs(response.get_data(as_text=True))
        self.assertIn("checked", form.toggle)
        self.assertNotIn("disabled", form.select)
        self.assertEqual([key for key, attrs in form.options.items() if "selected" in attrs], ["cwe"])

    def test_explicit_legacy_callers(self):
        client = self.app.test_client()
        with patch.object(intake, "create_pipeline_run") as create, patch.object(intake, "resolve_evalhub_host", return_value=""):
            for extra, expected in (({}, "factual"), ({"garak-owasp-profiles": "LLM09:2025,LLM03:2025"}, "LLM03:2025,LLM09:2025")):
                response = client.post("/intake/submit", data={"run-garak-owasp": "true", **extra})
                self.assertEqual(response.status_code, 302)
                params = create.call_args.args[1]
                self.assertEqual(params["run-garak-owasp"], "true")
                self.assertEqual(params["garak-owasp-profiles"], expected)
                self.assertEqual(params["run-garak-benchmarks"], "false")
            create.reset_mock()
            for invalid in ("avid", "LLM09:2025,factual", "LLM11:2025", ""):
                response = client.post("/intake/submit", data={"run-garak-owasp": "true", "garak-owasp-profiles": invalid})
                self.assertEqual(response.status_code, 400)
            create.assert_not_called()

    def test_new_report_status_and_detail_link_are_run_and_bucket_bound(self):
        from app.routes import requests as request_routes

        name, uid, task_uid = "example", "root-123", "task-456"
        pr = {"metadata": {"name": name, "namespace": "vllm", "uid": uid},
              "spec": {"params": [{"name": "run-garak-benchmarks", "value": "true"},
                                  {"name": "garak-benchmark-ids", "value": ",".join(LEGACY_IDS)},
                                  {"name": "security-s3-bucket", "value": "caller-bucket"}]}}
        key = f"modelops/{uid}/garak-benchmarks/{task_uid}/manifest.json"
        uri = "s3://intake-reports/" + key
        task = {"metadata": {"uid": task_uid, "ownerReferences": [{"uid": uid}]},
                "status": {"conditions": [{"type": "Succeeded", "status": "True"}],
                           "results": [{"name": "report-uri", "value": uri},
                                       {"name": "scan-state", "value": "evidence_gaps"}]}}
        with (
            patch.object(model_requests, "S3_SECURITY_BUCKET", "intake-reports"),
            patch.object(model_requests, "custom_api") as factory,
        ):
            api = factory.return_value
            api.list_namespaced_custom_object.return_value = {"items": [task]}
            api.get_namespaced_custom_object.return_value = {"spec": {"host": "viewer.example.org"}}

            def status():
                return model_requests.garak_request_status(pr)["garakBenchmarks"]

            actual = status()
            self.assertEqual(actual["label"], "Completed")
            self.assertEqual(actual["assessment"], "Provider reports missing")
            self.assertEqual(actual["profiles"], [GARAK_BENCHMARKS[name] for name in LEGACY_IDS])
            selector = api.list_namespaced_custom_object.call_args.kwargs["label_selector"]
            self.assertEqual(selector, "tekton.dev/pipelineRun=example,tekton.dev/pipelineTask=garak-benchmark-reports")
            with (
                patch.object(request_routes, "get_model_request", return_value=None),
                patch.object(request_routes, "get_pipeline_run", return_value=pr),
                patch.object(request_routes, "promotion_status", return_value={}),
                patch.object(request_routes, "get_lifecycle_profile", return_value={}),
            ):
                html = self.app.test_client().get("/requests/example").get_data(as_text=True)
                self.assertIn("Garak benchmark reports", html)
                self.assertIn("OWASP LLM Top 10, AVID, Intents, Quality, CWE", html)
                self.assertIn("viewer.example.org/?file=modelops%2Froot-123", html)
                self.assertIn("bucket=intake-reports", html)
                self.assertIn(">Open report</a>", html)
                self.assertNotIn("OWASP LLM 2025 scan", html)
            # Single-ID intake and diagnostic results remain visible if a later gate fails.
            pr["status"] = {"conditions": [{"type":"Succeeded", "status":"False"}]}
            old_param = pr["spec"]["params"][1]
            pr["spec"]["params"][1] = {"name":"garak-benchmark-id", "value":"intents"}
            task["status"]["results"][1]["value"] = "evaluation_error"
            self.assertEqual(status()["profiles"], ["Intents (intents)"])
            self.assertEqual(status()["uri"], uri)
            self.assertIn("error", status()["assessment"])
            task["status"]["results"][1]["value"] = "benchmark_failed"
            self.assertEqual(status()["assessment"], "EvalHub returned a failed verdict")
            self.assertEqual(status()["uri"], uri)
            pr["spec"]["params"][1] = old_param
            task["status"]["results"][1]["value"] = "evidence_gaps"
            # Neither the submitted nor the resolved pipeline bucket changes the viewer destination.
            requested_bucket = pr["spec"]["params"].pop()
            pr["status"] = {"pipelineSpec": {"params": [
                {"name": "security-s3-bucket", "default": "caller-default"},
            ]}}
            self.assertEqual(status()["uri"], uri)
            pr["spec"]["params"].append(requested_bucket)
            report = task["status"]["results"][0]
            for bad in (uri.replace(uid, "other"), uri.replace(task_uid, "other"), uri.replace("intake-reports", "caller-bucket"),
                        uri.replace("intake-reports", "caller-default"),
                        uri.replace("garak-benchmarks", "garak-owasp/2025"), uri + "?key=x", uri + "#",
                        uri.replace("s3://", "https://"), "s3://[broken"):
                with self.subTest(bad=bad):
                    report["value"] = bad
                    self.assertNotIn("uri", status())
                    self.assertNotIn("url", status())
            report["value"] = uri
            task["metadata"]["ownerReferences"] = [{"uid": "other"}]
            self.assertEqual(status()["label"], "Pending")
            pr["status"] = {"conditions": [{"type": "Succeeded", "status": "False"}]}
            self.assertEqual(status()["label"], "Did not run")
            pr["spec"]["params"][0]["value"] = "false"
            api.list_namespaced_custom_object.reset_mock()
            self.assertEqual(status(), {"label": "Off"})
            api.list_namespaced_custom_object.assert_not_called()

    def test_old_request_and_report_link(self):
        pr = {"metadata": {"name": "model", "namespace": "vllm", "uid": "intake-123"}, "spec": {}}
        api_path = "app.kubernetes.model_requests.custom_api"
        with patch(api_path) as factory:
            self.assertEqual(model_requests.owasp_status(pr), {"label": "Off"})
            factory.assert_not_called()
            pr["spec"]["params"] = [{"name": "run-garak-owasp", "value": "true"}]
            api = factory.return_value
            uri = "s3://security-scan-results/modelops/intake-123/garak-owasp/2025/task-456/manifest.json"
            task = {"metadata": {"uid": "task-456", "ownerReferences": [{"uid": "intake-123"}]},
                    "status": {"conditions": [{"type": "Succeeded", "status": "True"}],
                               "results": [{"name": "report-uri", "value": uri}]}}
            api.list_namespaced_custom_object.return_value = {"items": [task]}
            api.get_namespaced_custom_object.return_value = {"spec": {"host": "viewer.example.org"}}
            actual = model_requests.owasp_status(pr)
            self.assertEqual(actual["uri"], uri)
            self.assertIn("viewer.example.org/?file=modelops%2Fintake-123", actual["url"])
            task["status"]["results"][0]["value"] = uri.replace("intake-123", "other")
            self.assertNotIn("url", model_requests.owasp_status(pr))
            task["metadata"]["ownerReferences"][0]["uid"] = "other"
            pending = model_requests.owasp_status(pr)
            self.assertEqual(pending["label"], "Pending")
            self.assertEqual(pending["profiles"], ["Factual reliability (OWASP LLM09)"])


if __name__ == "__main__":
    unittest.main()
