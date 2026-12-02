"""Read a Tekton OWASP report result and verify its S3 artifacts without modifying them."""
import argparse
from contextlib import closing
import hashlib
import json
import subprocess
from urllib.parse import urlsplit

import boto3
from botocore.config import Config


def verify(s3, uri, run_uid, task_uid, bucket):
    prefix = f"modelops/{run_uid}/garak-owasp/2025/{task_uid}/"
    if uri != f"s3://{bucket}/{prefix}manifest.json":
        raise ValueError("Task result does not match the bucket, intake UID and TaskRun UID.")
    with closing(s3.get_object(Bucket=bucket, Key=prefix + "manifest.json")["Body"]) as stream:
        content = stream.read(131073)
    if len(content) > 131072:
        raise ValueError("Manifest exceeds the report format size limit.")
    manifest = json.loads(content)
    if (manifest.get("schema") not in {"modelops-owasp-manifest/2", "modelops-owasp-manifest/3"}
            or manifest.get("edition") != "2025" or manifest.get("intake_uid") != run_uid
            or manifest.get("taskrun_uid") != task_uid):
        raise ValueError("Manifest identity or OWASP edition does not match the TaskRun.")
    expected = {"report.html", "scan_results.summary.json"}
    if manifest.get("garak_run_id"):
        expected.add("native/owasp.report.jsonl")
    files = manifest["files"]
    if len(files) != len(expected) or {item["key"] for item in files} != {prefix + name for name in expected}:
        raise ValueError("Manifest file list does not match this report.")
    for item in files:
        digest, size = hashlib.sha256(), 0
        with closing(s3.get_object(Bucket=bucket, Key=item["key"])["Body"]) as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
                size += len(chunk)
        if size != item["bytes"] or digest.hexdigest() != item["sha256"]:
            raise ValueError("Stored content differs from the manifest for " + item["key"])
    return manifest["scan_state"], len(files)


def oc_get(namespace, *args):
    result = subprocess.run(["oc", "-n", namespace, "get", *args, "-o", "json"],
                            text=True, stdout=subprocess.PIPE, check=True)
    return json.loads(result.stdout)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("namespace")
    parser.add_argument("pipeline_run")
    parser.add_argument("--endpoint", help="Reachable URL for the same S3 store, e.g. a local port-forward.")
    args = parser.parse_args()
    run = oc_get(args.namespace, "pipelinerun.tekton.dev", args.pipeline_run)
    uid = run["metadata"]["uid"]
    label = f"tekton.dev/pipelineRun={run['metadata']['name']},tekton.dev/pipelineTask=garak-owasp-scan"
    listed = oc_get(args.namespace, "taskruns.tekton.dev", "-l", label)["items"]
    owned = [t for t in listed if any(r.get("kind") == "PipelineRun" and r.get("uid") == uid
                                     for r in t["metadata"].get("ownerReferences", []))]
    if not owned:
        raise SystemExit("No OWASP TaskRun for this intake. Check the opt-in and the preceding sandbox tasks.")
    task = max(owned, key=lambda t: (t["metadata"]["creationTimestamp"], t["metadata"]["name"]))
    status = task.get("status", {})
    results = {r["name"]: r["value"] for r in status.get("results", status.get("taskResults", []))}
    if not results.get("report-uri"):
        raise SystemExit("The latest OWASP TaskRun has not returned a verified report URI. Inspect its publish step.")
    params = {p["name"]: p["value"] for p in task["spec"]["params"]}
    endpoint = args.endpoint or params["s3-endpoint"]
    parsed = urlsplit(endpoint)
    if parsed.scheme not in {"https", "http"} or not parsed.netloc or parsed.username or parsed.password:
        raise SystemExit("Supply the reachable HTTP(S) endpoint of the report's S3 store.")
    client = boto3.client("s3", endpoint_url=endpoint, config=Config(
        connect_timeout=5, read_timeout=30, retries={"total_max_attempts": 3}, s3={"addressing_style": "path"}))
    state, count = verify(client, results["report-uri"], uid, task["metadata"]["uid"], params["s3-bucket"])
    if results.get("scan-state") != state:
        raise ValueError("The scan state in Tekton differs from the published manifest.")
    print(f"{results['report-uri']}\nVerified {count} report artifacts by byte count and SHA-256. Scan state: {state}.")


if __name__ == "__main__":
    main()
