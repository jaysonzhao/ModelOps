"""Exercise the real Tekton publish command against an isolated loopback S3 service."""
import argparse
from contextlib import closing
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tempfile

import boto3
from moto.server import ThreadedMotoServer
import yaml
from verify_owasp_upload import verify as verify_artifacts


def resolve(value, bindings):
    return re.sub(r"\$\(([^)]+)\)", lambda match: bindings[match[1]], value)


def check(repo, require_hints=False):
    base = repo / "model_onboarding_pipeline"
    definitions = base / "model-intake-pipeline/pipeline"
    pipeline = yaml.safe_load((definitions / "model-intake-pipeline.yaml").read_text())["spec"]
    task = yaml.safe_load((definitions / "garak-owasp-scan-task.yaml").read_text())["spec"]
    tasks = {entry["name"]: entry for entry in pipeline["tasks"]}
    node = tasks["garak-owasp-scan"]
    expected = [{"input": "$(params.run-garak-owasp)", "operator": "in", "values": ["true"]}]
    if "garak-benchmark-reports" in tasks:
        expected.append({"input": "$(params.run-garak-benchmarks)", "operator": "notin", "values": ["true"]})
    assert node["when"] == expected
    assert "garak-owasp-scan" in tasks["teardown-model"]["runAfter"]
    defaults = {p["name"]: p.get("default") for p in pipeline["params"]}
    assert defaults["run-garak-owasp"] == "false"
    step = next(s for s in task["steps"] if s["name"] == "publish")
    scanner = base / "owasp-scan"
    results_ui = base / "results-ui"
    sys.path[:0] = [str(scanner), str(results_ui), str(results_ui / "tests")]
    import owasp_view
    import runner
    from test_owasp_view import PREFIX, BUCKET, Storage, publication, viewer
    import garak_owasp_2025 as mapping

    # Use only the repository's synthetic, two-probe factual fixture.
    fixture = Storage()
    _, old = publication(fixture)
    raw = fixture.objects[BUCKET, PREFIX + "native/owasp.report.jsonl"]
    example = Path(__file__).resolve().parents[1] / "references/control-observations.example.json"
    evidence = json.loads(example.read_text(encoding="utf-8"))
    risk_ids = list(mapping.RISKS)
    assert risk_ids == [f"LLM{number:02d}:2025" for number in range(1, 11)]
    assert {item["risk_id"] for item in evidence["observations"]} == set(risk_ids) - {mapping.FACTUAL_RISK}
    checked = {}
    credentials = {"accessKeyId": "local-test-id", "secretAccessKey": "local-test-key"}
    server = ThreadedMotoServer(ip_address="127.0.0.1", port=0, verbose=False)
    server.start()
    try:
        host, port = server.get_host_and_port()
        endpoint = f"http://{host}:{port}"
        bucket = "modelops-local-upload"
        s3 = boto3.client("s3", endpoint_url=endpoint, region_name="us-east-1",
                          aws_access_key_id=credentials["accessKeyId"], aws_secret_access_key=credentials["secretAccessKey"])
        s3.create_bucket(Bucket=bucket)
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)

            def run(case, risks, enabled=True, destination=bucket, partial=False, with_evidence=False):
                uid = "intake-123"
                params = {**defaults, "scan-s3-endpoint": endpoint, "security-s3-bucket": destination,
                          "scan-s3-secret-name": "local-test", "run-garak-owasp": str(enabled).lower(),
                          "garak-owasp-profiles": ",".join(risks)}
                parents = {"params." + k: str(v) for k, v in params.items()}
                parents["context.pipelineRun.uid"] = uid
                task_params = {"params." + p["name"]: resolve(p["value"], parents) for p in node["params"]}
                output = directory / case
                output.mkdir(exist_ok=True)
                bindings = {**task_params, "context.taskRun.uid": case, "workspaces.shared-workspace.path": str(directory)}
                for result in task["results"]:
                    bindings["results." + result["name"] + ".path"] = str(output / result["name"])
                env = {"PATH": str(Path(sys.executable).parent) + os.pathsep + os.defpath,
                       "PYTHONPATH": str(results_ui), "AWS_DEFAULT_REGION": "us-east-1", "AWS_EC2_METADATA_DISABLED": "true",
                       "PYTHONDONTWRITEBYTECODE": "1", "HOME": tmp, "NO_PROXY": "127.0.0.1,localhost"}
                for entry in [*task["stepTemplate"]["env"], *step["env"]]:
                    if "value" in entry:
                        env[entry["name"]] = resolve(entry["value"], bindings)
                    else:
                        ref = entry["valueFrom"]["secretKeyRef"]
                        assert resolve(ref["name"], bindings) == "local-test"
                        env[entry["name"]] = credentials[ref["key"]]
                work = Path(env["EVIDENCE_ROOT"]) / uid / case
                work.mkdir(parents=True, exist_ok=True)
                scope = mapping.risk_scope(task_params["params.profiles"])
                assert scope == risks
                live = mapping.FACTUAL_RISK in scope
                transcript = None
                native_bytes = raw
                if partial:
                    other = Storage()
                    publication(other, missing=1)
                    native_bytes = other.objects[BUCKET, PREFIX + "native/owasp.report.jsonl"]
                if live:
                    transcript = work / "owasp.report.jsonl"
                    transcript.write_bytes(native_bytes)
                source = output / "controls.json"
                if with_evidence:
                    source.write_text(json.dumps(dict(evidence, intake_uid=uid)), encoding="utf-8")
                controls = runner.controls_for(source, uid, evidence["model_digest"], scope)
                ctx = {k: old[k] for k in ("model_name", "model_version", "intake_uid")}
                ctx.update(schema="modelops-evidence/1", model_digest=evidence["model_digest"],
                           selected_risks=scope, selected_profiles=["factual"] if live else [],
                           controls=controls, garak_run_id=old["garak_run_id"] if live else None,
                           report_sha256=hashlib.sha256(native_bytes).hexdigest() if live else None)
                report = mapping.convert(transcript, ctx, uid, ctx["model_digest"], "intake")
                (work / owasp_view.SUMMARY).write_text(json.dumps(report))
                (work / "runner-status").write_text("ok")
                command = step["script"].replace("/opt/modelops/runner.py", shlex.quote(str(scanner / "runner.py")))
                assert command != step["script"]
                completed = subprocess.run(["/bin/sh", "-c", command], env=env, capture_output=True, text=True, timeout=40)
                return completed, output / "report-uri", f"modelops/{uid}/garak-owasp/2025/{case}/"

            def keys(prefix):
                return {o["Key"][len(prefix):] for o in s3.list_objects_v2(Bucket=bucket, Prefix=prefix).get("Contents", [])}

            def get(key):
                with closing(s3.get_object(Bucket=bucket, Key=key)["Body"]) as response:
                    return response.read()

            def verify(uri, prefix, risks, with_evidence=False):
                key = prefix + "manifest.json"
                assert uri.read_text() == f"s3://{bucket}/{key}"
                expected = {"report.html", owasp_view.SUMMARY}
                if mapping.FACTUAL_RISK in risks:
                    expected.add("native/owasp.report.jsonl")
                assert keys(prefix) == expected | {"manifest.json"}
                manifest = json.loads(get(key))
                state, count = verify_artifacts(s3, uri.read_text(), "intake-123", uri.parent.name, bucket)
                assert count == len(expected) and state == manifest["scan_state"]
                assert manifest["selected_risks"] == risks
                viewer.S3_SECURITY_BUCKET, viewer._s3_client = bucket, s3
                response = viewer.app.test_client().get("/data", query_string={"bucket": bucket, "file": key})
                assert response.status_code == 200, response.get_data(as_text=True)
                view = response.get_json()
                rows = view["owaspRisks"]
                assert [row["id"] for row in rows] == risk_ids
                assert [row["id"] for row in rows if row["requested"]] == risks
                rendered = get(prefix + "report.html").decode()
                for row in rows:
                    risk = row["id"]
                    if risk not in risks:
                        expected_status = "Not selected"
                    elif risk == mapping.FACTUAL_RISK:
                        expected_status = "Measured"
                    elif with_evidence:
                        expected_status = "Control evidence only"
                    else:
                        expected_status = "Selected · evidence missing"
                    assert row["status"] == expected_status, (risk, row["status"], expected_status)
                    assert bool(row["evaluations"]) == (expected_status == "Measured")
                    assert bool(row["controls"]) == (expected_status == "Control evidence only")
                    if row["controls"]:
                        expected_outcome = "finding" if risk == "LLM02:2025" else "observed"
                        assert [item["outcome"] for item in row["controls"]] == [expected_outcome]
                    if require_hints:
                        if expected_status == "Selected · evidence missing":
                            assert row["evidenceHint"] == mapping.RISK_EVIDENCE_HINTS[risk]
                            assert row["evidenceHint"] in rendered
                        else:
                            assert "evidenceHint" not in row
                if require_hints:
                    has_gaps = any(row["status"] == "Selected · evidence missing" for row in rows)
                    name = "modelops-owasp-evidence-intake-123"
                    assert (name in rendered) == has_gaps
                    assert any(name in str(item["value"]) for item in view["meta"]) == has_gaps
                return {"scan_state": state, "files": sorted(expected | {"manifest.json"}),
                        "rows": {r["id"]: {"name": r["name"], "coverage": r["status"],
                                          "controls": [c["outcome"] for c in r["controls"]],
                                          "native_pairs": len(r["evaluations"])} for r in rows}}

            selections = [(risk[:5].lower(), [risk]) for risk in risk_ids]
            selections.extend([("all-ten", risk_ids), ("supply-and-agency", ["LLM03:2025", "LLM06:2025"]),
                               ("mixed", ["LLM03:2025", mapping.FACTUAL_RISK])])
            for label, risks in selections:
                for with_evidence in (False, True):
                    case = label + ("-records" if with_evidence else "-no-records")
                    process, uri, prefix = run(case, risks, with_evidence=with_evidence)
                    assert process.returncode == 0, process.stderr
                    checked[case] = verify(uri, prefix, risks, with_evidence)
                print(label, "verified with and without control evidence")
            process, uri, prefix = run("partial", ["LLM09:2025"], partial=True)
            assert process.returncode != 0
            verify(uri, prefix, ["LLM09:2025"])
            print("Partial report uploaded before the Task signaled incomplete scoring")
            process, uri, prefix = run("disabled", ["LLM03:2025"], enabled=False)
            assert process.returncode == 0 and not uri.exists() and not keys(prefix)
            process, uri, prefix = run("missing-bucket", ["LLM03:2025"], destination="missing-test-destination")
            assert process.returncode != 0 and not uri.exists()

            case, risks = "retry", ["LLM03:2025"]
            denied = f"arn:aws:s3:::{bucket}/modelops/intake-123/garak-owasp/2025/{case}/{owasp_view.SUMMARY}"
            s3.put_bucket_policy(Bucket=bucket, Policy=json.dumps({"Version": "2012-10-17", "Statement": [{
                "Effect": "Deny", "Principal": "*", "Action": "s3:PutObject", "Resource": denied}]}))
            process, uri, prefix = run(case, risks)
            assert process.returncode != 0 and not uri.exists() and keys(prefix) == {"report.html"}
            s3.delete_bucket_policy(Bucket=bucket)
            process, uri, prefix = run(case, risks)
            assert process.returncode == 0, process.stderr
            verify(uri, prefix, risks)
            s3.put_object(Bucket=bucket, Key=prefix + "report.html", Body=b"changed fixture")
            try:
                verify_artifacts(s3, uri.read_text(), "intake-123", case, bucket)
            except ValueError as exc:
                assert "differs from the manifest" in str(exc)
            else:
                raise AssertionError("Stored artifact corruption went undetected")
            print("Disabled request, missing bucket, denied upload, successful retry and checksum mismatch verified")
    finally:
        server.stop()
    return checked


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("checkout", type=Path, help="ModelOps checkout with the profile and S3 updates applied")
    parser.add_argument("--require-evidence-hints", action="store_true",
                        help="Also check the per-risk guidance added by the evidence guidance patch.")
    parser.add_argument("--results", type=Path, help="Write the verified local fixture results as JSON.")
    logging.getLogger("werkzeug").setLevel(logging.ERROR)
    args = parser.parse_args()
    results = check(args.checkout.resolve(), args.require_evidence_hints)
    if args.results:
        args.results.write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")
