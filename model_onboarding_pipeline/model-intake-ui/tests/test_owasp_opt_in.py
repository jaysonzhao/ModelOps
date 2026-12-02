from html.parser import HTMLParser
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

    def test_invalid_form_redisplay(self):
        client = self.app.test_client()
        for supplied in ({}, {"run-garak-owasp": "true"}):
            response = client.post("/intake/submit", data={"model-id": "", **supplied})
            self.assertEqual(response.status_code, 400)
            box = Checkbox()
            box.feed(response.get_data(as_text=True))
            self.assertEqual("checked" in box.value, bool(supplied))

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
            self.assertEqual(model_requests.owasp_status(pr), {"label": "Pending"})


if __name__ == "__main__":
    unittest.main()
