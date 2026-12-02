#!/usr/bin/env python3
"""Create an isolated Binary Build context and per-run BuildConfig JSON."""

import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sys
from urllib.parse import urlsplit


def required(name):
    return os.environ.get(name, "").strip()


def die(message):
    raise SystemExit("ModelCar preparation failed: " + message)


def resolve_kind(source, uri, legacy):
    source = source.lower()
    if source == "auto":
        if legacy:
            return "oci", legacy
        if uri.startswith(("oci://", "docker://")):
            return "oci", uri
        if uri.startswith("s3://"):
            return "s3", uri
        if uri.startswith("https://"):
            return "https", uri
        if uri.startswith("hf://") or "://" not in uri:
            return "huggingface", uri
        die("unsupported source URI scheme; installed adapters: huggingface, s3, https, oci")
    if source not in ("huggingface", "s3", "https", "oci"):
        die("unknown model source; choose Hugging Face, S3, HTTPS, or OCI")
    return source, uri or (legacy if source == "oci" else "")


def main():
    context = Path("/workspace/build-context")
    state = Path("/workspace/modelcar-state")
    context.mkdir(parents=True, exist_ok=True)
    state.mkdir(parents=True, exist_ok=True)
    kind, uri = resolve_kind(required("MODEL_SOURCE") or "auto", required("SOURCE_URI"),
                             required("MODELCAR_IMAGE"))
    if kind == "oci" and not uri:
        die("OCI source URI is empty")
    if kind != "oci" and not uri and kind == "huggingface":
        uri = required("MODEL_ID")
    if kind != "oci" and not uri:
        die("source URI is required")
    for key in ("FETCH_IMAGE", "MODEL_BASE"):
        value = required(key)
        if not re.fullmatch(r"[^\s@]+(?:/[^\s@]+)*@sha256:[0-9a-f]{64}", value):
            die(key.lower().replace("_", "-") + " must be pinned to a sha256 digest")

    secret_name = required("SOURCE_SECRET_NAME")
    if secret_name and not re.fullmatch(r"[a-z0-9](?:[-a-z0-9]*[a-z0-9])?", secret_name):
        die("source Secret name is not a valid Kubernetes name")
    source_host_allowlist = [x.strip().lower() for x in required("SOURCE_HOST_ALLOWLIST").split(",") if x.strip()]
    parsed = urlsplit(uri)
    if parsed.scheme in ("http", "https"):
        if parsed.username or parsed.password or parsed.fragment:
            die("source URLs cannot contain user credentials or fragments; use the source Secret")
        if parsed.query and uri != "secret://url":
            die("signed URL query credentials must be supplied through the source Secret key url")
    if kind == "oci":
        parsed_oci = urlsplit(uri.removeprefix("oci://").removeprefix("docker://"))
        if parsed_oci.username or parsed_oci.password or parsed_oci.query or parsed_oci.fragment:
            die("OCI references cannot contain inline credentials, queries, or fragments")
    spec = {
        "model_source": kind,
        "source_uri": uri,
        "source_revision": required("SOURCE_REVISION"),
        "source_sha256": required("SOURCE_SHA256"),
        "model_id": required("MODEL_ID"),
        "source_host_allowlist": source_host_allowlist,
    }
    (context / "source.json").write_text(json.dumps(spec, separators=(",", ":")), encoding="utf-8")
    (state / "source-kind").write_text(kind, encoding="utf-8")
    for name in ("Dockerfile", "fetch_model.py", "requirements.lock"):
        src = Path("/opt/modelcar-build-files") / name
        if not src.is_file():
            die("installer did not provide " + name)
        shutil.copyfile(src, context / name)

    uid = required("INTAKE_UID")
    if not re.fullmatch(r"[a-f0-9-]{36}", uid):
        die("intake UID is invalid")
    tag = "r-" + uid
    build_name = "modelcar-" + uid
    volumes = []
    if secret_name:
        volumes.append({
            "name": "source-credentials",
            "mounts": [{"destinationPath": "/run/modelops-source"}],
            "source": {"type": "Secret", "secret": {"secretName": secret_name}},
        })
    build_config = {
        "apiVersion": "build.openshift.io/v1",
        "kind": "BuildConfig",
        "metadata": {
            "name": build_name,
            "labels": {"app.kubernetes.io/managed-by": "modelops-intake",
                       "modelops.example.io/intake-uid": uid},
        },
        "spec": {
            "runPolicy": "Serial",
            "completionDeadlineSeconds": int(os.environ.get("BUILD_DEADLINE_SECONDS", "14400")),
            "successfulBuildsHistoryLimit": 2,
            "failedBuildsHistoryLimit": 2,
            "source": {"type": "Binary", "binary": {}},
            "strategy": {"type": "Docker", "dockerStrategy": {
                "buildArgs": [{"name": "FETCH_IMAGE", "value": required("FETCH_IMAGE")},
                              {"name": "MODEL_BASE", "value": required("MODEL_BASE")}],
                "env": [{"name": "MODELOPS_S3_SOURCE_ENDPOINT",
                         "value": required("SOURCE_S3_ENDPOINT")}],
                "volumes": volumes,
            }},
            "output": {"to": {"kind": "ImageStreamTag", "name": "modelcars:" + tag}},
            "triggers": [],
        },
    }
    encoded = json.dumps(build_config, sort_keys=True, separators=(",", ":")).encode()
    context_hash_input = bytearray(encoded)
    for name in ("source.json", "Dockerfile", "fetch_model.py", "requirements.lock"):
        context_hash_input.extend((context / name).read_bytes())
    context_hash = hashlib.sha256(context_hash_input).hexdigest()
    build_config["metadata"]["annotations"] = {"modelops.example.io/build-context-sha256": context_hash}
    (state / "buildconfig-sha256").write_text(context_hash, encoding="utf-8")
    (state / "buildconfig.json").write_text(json.dumps(build_config), encoding="utf-8")
    (state / "buildconfig-name").write_text(build_name, encoding="utf-8")
    (state / "image-tag").write_text(tag, encoding="utf-8")
    (state / "source-uri-safe").write_text(
        ("oci://" + uri.removeprefix("oci://").removeprefix("docker://")) if kind == "oci"
        else ("hf://" + uri.removeprefix("hf://") if kind == "huggingface" else uri.split("?", 1)[0]),
        encoding="utf-8")
    print("Prepared {} source for run-scoped ModelCar tag {}.".format(kind, tag))


if __name__ == "__main__":
    main()
