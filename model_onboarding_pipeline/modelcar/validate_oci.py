#!/usr/bin/env python3
"""Verify a remote OCI candidate contains regular files under /models."""

import json
from pathlib import Path
import tarfile


def fail(message):
    raise SystemExit("OCI ModelCar validation failed: " + message)


def blob(root, descriptor):
    algorithm, digest = descriptor["digest"].split(":", 1)
    path = root / "blobs" / algorithm / digest
    if not path.is_file():
        fail("OCI layer blob is missing")
    return path


def manifests(root):
    index = json.loads((root / "index.json").read_text(encoding="utf-8"))
    pending = list(index.get("manifests", []))
    found = []
    while pending:
        desc = pending.pop()
        value = json.loads(blob(root, desc).read_text(encoding="utf-8"))
        media = desc.get("mediaType", "")
        if "image.index" in media or "manifest.list" in media:
            pending.extend(value.get("manifests", []))
        else:
            found.append(value)
    return found


def main():
    root = Path("/workspace/modelcar-state/oci-source")
    if not (root / "oci-layout").is_file():
        fail("registry copy did not produce an OCI layout")
    models = set()
    for manifest in manifests(root):
        for layer in manifest.get("layers", []):
            path = blob(root, layer)
            try:
                with tarfile.open(path, "r:*") as archive:
                    for member in archive:
                        name = member.name.lstrip("./")
                        if name.startswith("models/") and member.isfile():
                            models.add(name)
                        if name == "models" and member.isdir():
                            models.add("models/")
            except (tarfile.TarError, OSError) as exc:
                fail("could not inspect a ModelCar layer: " + type(exc).__name__)
    if not any(name.startswith("models/") and name != "models/" for name in models):
        fail("the OCI image has no regular files under /models")
    print("Verified {} regular file(s) under /models in the OCI source.".format(len(models)))


if __name__ == "__main__":
    main()
