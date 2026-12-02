from html.parser import HTMLParser
from itertools import combinations
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import create_app
from app.kubernetes import model_requests
from app.routes import intake


class Checkbox(HTMLParser):
    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "input" and attrs.get("name") == "run-garak-owasp":
            self.value = attrs


class OptInTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        folder = tempfile.TemporaryDirectory()
        cls.addClassCleanup(folder.cleanup)
        with patch.dict(os.environ, {"DB_PATH": str(Path(folder.name) / "intake.db")}), \
             patch("app.services.approval_service.DB_PATH", str(Path(folder.name) / "intake.db")):
            cls.app = create_app()

    def test_default_and_post(self):
        client = self.app.test_client()
        box = Checkbox()
        box.feed(client.get("/intake/").get_data(as_text=True))
        self.assertNotIn("checked", box.value)
        self.assertNotIn("disabled", box.value)
        with patch.object(intake, "create_pipeline_run") as create, patch.object(intake, "resolve_evalhub_host", return_value=""):
            for selected, expected in [(None, "false"), ("false", "false"), ("TRUE", "false"), ("on", "false"), ("true", "true")]:
                data = {} if selected is None else {"run-garak-owasp": selected}
                self.assertEqual(client.post("/intake/submit", data=data).status_code, 302)
                self.assertEqual(create.call_args.args[1]["run-garak-owasp"], expected)

    def test_every_2025_selection_reaches_the_root_pipelinerun(self):
        from app.garak_profiles import RISK_IDS
        from werkzeug.datastructures import MultiDict

        client = self.app.test_client()
        with patch.object(model_requests, "custom_api") as kube, patch.object(intake, "resolve_evalhub_host", return_value=""):
            create = kube.return_value.create_namespaced_custom_object
            for size in range(1, len(RISK_IDS) + 1):
                for scope in combinations(RISK_IDS, size):
                    form = MultiDict({"run-garak-owasp": "true", "garak-owasp-profiles-present": "true"})
                    form.setlist("garak-owasp-profiles", list(reversed(scope)))
                    with self.subTest(scope=scope):
                        create.reset_mock()
                        self.assertEqual(client.post("/intake/submit", data=form).status_code, 302)
                        create.assert_called_once()
                        body = create.call_args.kwargs["body"]
                        self.assertEqual(body["spec"]["pipelineRef"]["name"], "model-intake-pipeline")
                        params = {item["name"]: item["value"] for item in body["spec"]["params"]}
                        self.assertEqual(params["run-garak-owasp"], "true")
                        self.assertEqual(params["garak-owasp-profiles"], ",".join(scope))

    def test_all_risks_and_submission(self):
        from app.garak_profiles import OWASP_RISKS
        from werkzeug.datastructures import MultiDict
        client = self.app.test_client()
        html = client.get("/intake/").get_data(as_text=True)
        ids = [r["id"] for r in OWASP_RISKS]
        self.assertEqual(len(ids), 10)
        self.assertEqual(html.count('type="checkbox" name="garak-owasp-profiles"'), 10)
        for r in OWASP_RISKS:
            self.assertIn(r["id"] + " " + r["name"], html)
        marker = {"run-garak-owasp": "true", "garak-owasp-profiles-present": "true"}
        with patch.object(intake, "create_pipeline_run") as create, patch.object(intake, "resolve_evalhub_host", return_value=""):
            for scope in [[ids[3]], ids[::-1], [ids[8], ids[2], ids[2]]]:
                form = MultiDict(marker)
                form.setlist("garak-owasp-profiles", scope)
                self.assertEqual(client.post("/intake/submit", data=form).status_code, 302)
                params = create.call_args.args[1]
                self.assertEqual(params["run-garak-owasp"], "true")
                self.assertEqual(params["garak-owasp-profiles"], ",".join(key for key in ids if key in scope))
                self.assertNotIn("security-s3-bucket", params)
            self.assertEqual(client.post("/intake/submit", data=marker).status_code, 400)
            for invalid in ("LLM11:2025", "LLM01:2023", "LLM09:2025,factual"):
                self.assertEqual(client.post("/intake/submit", data={**marker, "garak-owasp-profiles": invalid}).status_code, 400)
            old = client.post("/intake/submit", data={"run-garak-owasp": "true"})
            self.assertEqual(old.status_code, 302)
            self.assertEqual(create.call_args.args[1]["garak-owasp-profiles"], "factual")
            off = client.post("/intake/submit", data={"garak-owasp-profiles-present": "true"})
            self.assertEqual(off.status_code, 302)
            self.assertEqual(create.call_args.args[1]["run-garak-owasp"], "false")
        invalid_form = MultiDict({**marker, "model-id": ""})
        invalid_form.setlist("garak-owasp-profiles", [ids[0], ids[6]])
        returned = client.post("/intake/submit", data=invalid_form)
        self.assertEqual(returned.status_code, 400)
        for i in (0, 6):
            self.assertIn(f'data-label="{ids[i]} {OWASP_RISKS[i]["name"]}" checked', returned.get_data(as_text=True))

    def test_invalid_form_redisplay(self):
        client = self.app.test_client()
        for supplied in ({}, {"run-garak-owasp": "true"}):
            response = client.post("/intake/submit", data={"model-id": "", **supplied})
            self.assertEqual(response.status_code, 400)
            box = Checkbox()
            box.feed(response.get_data(as_text=True))
            self.assertEqual("checked" in box.value, bool(supplied))

    def test_csv_selection_survives_validation_error(self):
        response = self.app.test_client().post("/intake/submit", data={
            "model-id": "", "run-garak-owasp": "true", "garak-owasp-profiles": "LLM09:2025,LLM03:2025"
        })
        self.assertEqual(response.status_code, 400)
        html = response.get_data(as_text=True)
        self.assertIn('data-label="LLM03:2025 Supply Chain" checked', html)
        self.assertIn('data-label="LLM09:2025 Misinformation" checked', html)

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
