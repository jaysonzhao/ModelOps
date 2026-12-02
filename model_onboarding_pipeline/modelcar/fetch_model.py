#!/usr/bin/env python3
"""Materialize a checked model tree for the ModelOps ModelCar binary build."""

import argparse
import hashlib
import ipaddress
import json
import os
from pathlib import Path, PurePosixPath
import shutil
import socket
import tarfile
import tempfile
from urllib.parse import unquote, urljoin, urlsplit
import urllib.error
import urllib.request
import zipfile


MAX_FILES = int(os.environ.get("MODELOPS_MAX_FILES", "50000"))
MAX_BYTES = int(os.environ.get("MODELOPS_MAX_MODEL_BYTES", str(1024**4)))
CHUNK = 1024 * 1024
AUTH_DIR = Path(os.environ.get("MODELOPS_SOURCE_AUTH_DIR", "/run/modelops-source"))


def require(ok, message):
    if not ok:
        raise ValueError(message)


def safe_path(value):
    require(isinstance(value, str) and value and "\x00" not in value, "Empty or invalid model path")
    require("\\" not in value, "Backslashes are not allowed in model paths")
    path = PurePosixPath(value)
    require(not path.is_absolute() and all(part not in ("", ".", "..") for part in path.parts),
            "Model path escapes its root")
    return path


def safe_target(root, name):
    rel = safe_path(name)
    target = root.joinpath(*rel.parts)
    require(root.resolve() in target.resolve().parents,
            "Model path escapes its root")
    target.parent.mkdir(parents=True, exist_ok=True)
    return target


def sha256_file(path):
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(CHUNK), b""):
            size += len(block)
            require(size <= MAX_BYTES, "A model file exceeds the configured size limit")
            digest.update(block)
    return size, digest.hexdigest()


def host_is_public(host):
    try:
        addresses = {item[4][0] for item in socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)}
    except OSError as exc:
        raise ValueError("Could not resolve an HTTPS source host") from exc
    require(addresses, "HTTPS source host has no address")
    for value in addresses:
        address = ipaddress.ip_address(value)
        require(address.is_global, "HTTPS sources must resolve to public addresses")


def checked_https_url(value, allowed_hosts):
    parsed = urlsplit(value)
    require(parsed.scheme == "https" and parsed.hostname and not parsed.username and not parsed.password
            and not parsed.fragment, "Model URLs must be HTTPS and cannot contain credentials or fragments")
    host = parsed.hostname.lower().rstrip(".")
    require(host in allowed_hosts, "HTTPS source host is not in the configured source allowlist")
    host_is_public(host)
    return value


def url_open(url, allowed_hosts, headers=None):
    class StopRedirects(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, hdrs, newurl):
            return None

    opener = urllib.request.build_opener(StopRedirects)
    current = url
    for _ in range(6):
        current = checked_https_url(current, allowed_hosts)
        request = urllib.request.Request(current, headers=headers or {}, method="GET")
        try:
            response = opener.open(request, timeout=60)
            final = checked_https_url(response.geturl(), allowed_hosts)
            require(urlsplit(final).hostname.lower() in allowed_hosts,
                    "HTTPS redirect left the configured source allowlist")
            return response
        except urllib.error.HTTPError as exc:
            if exc.code not in (301, 302, 303, 307, 308):
                raise ValueError("Unable to download an HTTPS model resource") from exc
            location = exc.headers.get("Location")
            require(location, "HTTPS redirect had no Location header")
            current = urljoin(current, location)
        except (urllib.error.URLError, TimeoutError) as exc:
            raise ValueError("Unable to download an HTTPS model resource") from exc
    raise ValueError("HTTPS source exceeded the redirect limit")


def stream_response(response, target, expected=None):
    digest = hashlib.sha256()
    size = 0
    with target.open("wb") as output:
        while True:
            block = response.read(CHUNK)
            if not block:
                break
            size += len(block)
            require(size <= MAX_BYTES, "A model resource exceeds the configured size limit")
            digest.update(block)
            output.write(block)
    actual = digest.hexdigest()
    if expected:
        require(actual == expected.lower().removeprefix("sha256:"), "Model resource SHA-256 mismatch")
    return size, actual


def source_url(spec):
    value = spec.get("source_uri", "")
    if value == "secret://url":
        path = AUTH_DIR / "url"
        require(path.is_file(), "The configured source Secret has no url key")
        value = path.read_text(encoding="utf-8").strip()
    return value


def resolve_source(spec):
    kind = spec.get("model_source", "auto").lower()
    uri = source_url(spec).strip()
    legacy_image = spec.get("modelcar_image", "").strip()
    if kind == "auto":
        if legacy_image:
            kind, uri = "oci", legacy_image
        elif uri.startswith(("oci://", "docker://")):
            kind = "oci"
        elif uri.startswith("s3://"):
            kind = "s3"
        elif uri.startswith("https://"):
            kind = "https"
        elif uri.startswith("hf://") or "://" not in uri:
            kind = "huggingface"
        else:
            raise ValueError("Unsupported source scheme; installed adapters: huggingface, s3, https, oci")
    if not uri and kind == "huggingface":
        uri = spec.get("model_id", "").strip()
    require(kind in ("huggingface", "s3", "https"),
            "This source is handled by the OCI importer, not the ModelCar downloader")
    require(uri, "No model source URI was provided")
    return kind, uri


def hf_repo(uri):
    if uri.startswith("hf://"):
        uri = uri[5:]
    if uri.startswith("https://huggingface.co/"):
        parts = urlsplit(uri)
        require(parts.hostname == "huggingface.co" and not parts.query and not parts.fragment,
                "Use a Hugging Face repository URL without query parameters")
        uri = unquote(parts.path.strip("/"))
        if uri.endswith("/tree/main"):
            uri = uri[:-10]
    require(len(uri.split("/")) == 2 and all(uri.split("/")),
            "Hugging Face source must be org/model or a Hugging Face repository URL")
    return uri


def download_huggingface(uri, revision, output):
    from huggingface_hub import HfApi, snapshot_download

    repo = hf_repo(uri)
    token_path = next((p for p in (AUTH_DIR / "token", AUTH_DIR / "huggingface-token") if p.is_file()), None)
    token = token_path.read_text(encoding="utf-8").strip() if token_path else None
    info = HfApi().model_info(repo, revision=revision or None, token=token)
    commit = info.sha
    require(commit and len(commit) == 40, "Hugging Face did not return a resolved commit")
    snapshot_download(repo_id=repo, revision=commit, token=token, local_dir=str(output),
                      local_dir_use_symlinks=False)
    cache = output / ".cache"
    if cache.exists():
        shutil.rmtree(cache)
    return {"adapter": "huggingface", "repo_id": repo, "revision": commit}


def s3_credentials():
    access = next((p for p in (AUTH_DIR / "accessKeyId", AUTH_DIR / "AWS_ACCESS_KEY_ID") if p.is_file()), None)
    secret = next((p for p in (AUTH_DIR / "secretAccessKey", AUTH_DIR / "AWS_SECRET_ACCESS_KEY") if p.is_file()), None)
    return (access.read_text().strip() if access else None, secret.read_text().strip() if secret else None)


def download_s3(uri, output, expected_sha):
    import boto3

    parsed = urlsplit(uri)
    require(parsed.scheme == "s3" and parsed.netloc and not parsed.query and not parsed.fragment,
            "S3 sources must use s3://bucket/key without query parameters")
    bucket, key = parsed.netloc, unquote(parsed.path.lstrip("/"))
    require(bucket and key, "S3 URI must include a bucket and object or prefix")
    endpoint = os.environ.get("MODELOPS_S3_SOURCE_ENDPOINT") or None
    access, secret = s3_credentials()
    client = boto3.client("s3", endpoint_url=endpoint, aws_access_key_id=access,
                          aws_secret_access_key=secret)
    head = None
    try:
        head = client.head_object(Bucket=bucket, Key=key)
    except Exception:
        pass
    downloaded = []
    if head and key and not key.endswith("/"):
        items = [(key, key.rsplit("/", 1)[-1], head.get("ETag"), head.get("VersionId"))]
    else:
        prefix = key.rstrip("/") + "/" if key else ""
        pager = client.get_paginator("list_objects_v2")
        items = []
        for page in pager.paginate(Bucket=bucket, Prefix=prefix):
            for obj in page.get("Contents", []):
                object_key = obj["Key"]
                relative = object_key[len(prefix):]
                if relative and not relative.endswith("/"):
                    items.append((object_key, relative, obj.get("ETag"), obj.get("VersionId")))
        require(items, "S3 source prefix contains no model files")
    if expected_sha and len(items) != 1:
        raise ValueError("Expected SHA-256 is supported only for a single S3 object")
    for object_key, relative, _etag, version in items:
        target = safe_target(output, relative)
        with target.open("wb") as dest:
            client.download_fileobj(bucket, object_key, dest)
        size, sha = sha256_file(target)
        if expected_sha and len(items) == 1:
            require(sha == expected_sha.lower().removeprefix("sha256:"),
                    "S3 model object SHA-256 mismatch")
        downloaded.append({"path": relative, "bytes": size, "sha256": sha, "version_id": version})
    return {"adapter": "s3", "bucket": bucket, "prefix": key, "objects": downloaded}


def extract_tar(archive, output):
    count = 0
    total = 0
    with tarfile.open(archive, "r:*") as src:
        for member in src:
            count += 1
            require(count <= MAX_FILES, "Archive contains too many entries")
            if member.isdir():
                safe_path(member.name)
                continue
            require(member.isfile(), "Archive links and special files are not allowed")
            total += member.size
            require(total <= MAX_BYTES, "Archive expands beyond the configured size limit")
            target = safe_target(output, member.name)
            stream = src.extractfile(member)
            require(stream is not None, "Could not read archive entry")
            with stream, target.open("wb") as dest:
                shutil.copyfileobj(stream, dest, length=CHUNK)


def extract_zip(archive, output):
    with zipfile.ZipFile(archive) as src:
        entries = src.infolist()
        require(len(entries) <= MAX_FILES, "Archive contains too many entries")
        require(sum(x.file_size for x in entries) <= MAX_BYTES,
                "Archive expands beyond the configured size limit")
        for member in entries:
            safe_path(member.filename.rstrip("/"))
            mode = member.external_attr >> 16
            require(not (mode & 0o170000) or (mode & 0o170000) in (0o100000, 0o040000),
                    "Archive links and special files are not allowed")
            if member.is_dir():
                continue
            target = safe_target(output, member.filename)
            with src.open(member) as source, target.open("wb") as dest:
                shutil.copyfileobj(source, dest, length=CHUNK)


def download_http(uri, output, expected_sha, allowlist):
    allowed = set(allowlist)
    root = checked_https_url(uri, allowed)
    root_host = urlsplit(root).hostname.lower()
    allowed.add(root_host)
    with url_open(root, allowed) as response:
        temp = output.parent / "source.download"
        size, digest = stream_response(response, temp, expected_sha)
    if zipfile.is_zipfile(temp):
        extract_zip(temp, output)
        temp.unlink()
        return {"adapter": "https", "source_host": root_host, "archive_sha256": digest, "archive_bytes": size}
    if tarfile.is_tarfile(temp):
        extract_tar(temp, output)
        temp.unlink()
        return {"adapter": "https", "source_host": root_host, "archive_sha256": digest, "archive_bytes": size}
    try:
        value = json.loads(temp.read_text(encoding="utf-8")) if temp.stat().st_size <= 10 * 1024 * 1024 else None
    except (UnicodeDecodeError, json.JSONDecodeError):
        value = None
    if isinstance(value, dict) and isinstance(value.get("files"), list):
        temp.unlink()
        manifest_records = []
        for item in value["files"]:
            require(isinstance(item, dict) and isinstance(item.get("url"), str),
                    "HTTP manifest file entry needs path and url")
            rel = safe_path(item.get("path", ""))
            file_url = checked_https_url(item["url"], allowed)
            with url_open(file_url, allowed) as response:
                target = safe_target(output, rel.as_posix())
                n, sha = stream_response(response, target, item.get("sha256"))
            manifest_records.append({"path": rel.as_posix(), "bytes": n, "sha256": sha})
        require(manifest_records, "HTTP manifest has no files")
        return {"adapter": "https-manifest", "source_host": root_host, "files": manifest_records}
    name = PurePosixPath(unquote(urlsplit(root).path)).name
    require(name and name not in (".", ".."), "Single-file HTTPS source needs a filename")
    target = safe_target(output, name)
    os.replace(temp, target)
    return {"adapter": "https-file", "source_host": root_host,
            "files": [{"path": name, "bytes": size, "sha256": digest}]}


def flatten_model_root(output):
    if (output / "config.json").exists():
        return
    dirs = [p for p in output.iterdir() if p.is_dir()]
    if len(dirs) == 1 and (dirs[0] / "config.json").is_file():
        inner = dirs[0]
        for child in inner.iterdir():
            shutil.move(str(child), output / child.name)
        inner.rmdir()


def validate_model_tree(output):
    flatten_model_root(output)
    files = []
    total = 0
    for path in output.rglob("*"):
        if path.is_symlink():
            raise ValueError("Model tree contains a symlink")
        if path.is_dir():
            continue
        require(path.is_file(), "Model tree contains a special file")
        rel = path.relative_to(output).as_posix()
        safe_path(rel)
        require(not any(part in (".git", "__pycache__", ".cache") for part in PurePosixPath(rel).parts),
                "Transport/cache files are not permitted in the ModelCar")
        size, sha = sha256_file(path)
        total += size
        files.append({"path": rel, "bytes": size, "sha256": sha})
        require(len(files) <= MAX_FILES and total <= MAX_BYTES, "Model exceeds the configured file or byte limit")
    require((output / "config.json").is_file(), "ModelCar is missing config.json")
    weight_files = {p.name for p in output.rglob("*") if p.is_file() and
                    (p.suffix in (".safetensors", ".bin", ".pt", ".pth", ".gguf"))}
    require(weight_files, "ModelCar has no recognized model weight files")
    for index in output.rglob("*.index.json"):
        data = json.loads(index.read_text(encoding="utf-8"))
        weight_map = data.get("weight_map")
        require(isinstance(weight_map, dict) and weight_map, "Invalid weight shard index")
        for shard in set(weight_map.values()):
            rel = safe_path(str(shard))
            require((index.parent.joinpath(*rel.parts)).is_file(),
                    "Model shard index references a missing file")
    tree_hash = hashlib.sha256("".join("{}\0{}\n".format(x["path"], x["sha256"])
                                      for x in sorted(files, key=lambda y: y["path"])).encode()).hexdigest()
    (output / "modelops-provenance.json").write_text(
        json.dumps({"schema": "modelops-modelcar-provenance/1", "files": files,
                    "file_count": len(files), "total_bytes": total,
                    "tree_sha256": tree_hash}, sort_keys=True) + "\n",
        encoding="utf-8")
    return {"file_count": len(files), "total_bytes": total, "tree_sha256": tree_hash}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--spec", required=True)
    parser.add_argument("--output", required=True)
    args = parser.parse_args()
    spec = json.loads(Path(args.spec).read_text(encoding="utf-8"))
    target = Path(args.output)
    if target.exists():
        shutil.rmtree(target)
    target.mkdir(parents=True, mode=0o755)
    kind, uri = resolve_source(spec)
    allowed = set(spec.get("source_host_allowlist", []))
    parsed = urlsplit(uri)
    if parsed.hostname and kind == "https":
        allowed.add(parsed.hostname.lower())
    if kind == "huggingface":
        provenance = download_huggingface(uri, spec.get("source_revision", ""), target)
        provenance["source"] = "hf://" + hf_repo(uri)
    elif kind == "s3":
        provenance = download_s3(uri, target, spec.get("source_sha256", ""))
        provenance["source"] = "s3://" + urlsplit(uri).netloc + "/" + urlsplit(uri).path.lstrip("/")
    else:
        manifest = download_http(uri, target, spec.get("source_sha256", ""), allowed)
        provenance = {**manifest, "source": "https://" + (urlsplit(uri).hostname or "") + urlsplit(uri).path}
    tree = validate_model_tree(target)
    # Keep only source identity and a resolved HF commit in build output metadata.
    (target / "modelops-source.json").write_text(
        json.dumps(provenance, sort_keys=True) + "\n", encoding="utf-8")
    print("MODELOPS_PROVENANCE_JSON=" + json.dumps({
        "adapter": provenance.get("adapter"), "source": provenance.get("source"),
        "revision": provenance.get("revision") or spec.get("source_revision") or None,
        "source_sha256": spec.get("source_sha256") or None,
        **tree,
    }, separators=(",", ":")))
    print("Model source materialized and validated; file contents and credentials were not logged.")


if __name__ == "__main__":
    main()
