"""Bounded same-origin proxy to the ModelGuard model-ID license preview."""

import http.client
import json
import os
import re
import ssl
import time
from datetime import datetime
from urllib.parse import urlsplit


MAX_REQUEST_BYTES = 4096
MAX_RESPONSE_BYTES = 1024 * 1024
MAX_SAFE_INTEGER = 2**53 - 1
MODEL_COMPONENT = re.compile(r"[A-Za-z0-9_](?:[A-Za-z0-9_.-]{0,94}[A-Za-z0-9_])?\Z")
USE_CASES = {"commercial", "saas", "medical", "research", "education", "government"}
SEVERITIES = {"error", "warning", "info"}
SOURCES = {
    "huggingface", "gguf_file", "onnx_file", "api_reference", "docker_image",
    "ollama_config", "llamacpp_config", "vllm_config", "code_import",
}

ERRORS = {
    "INVALID_REQUEST": (400, "Check the model ID, use case, and MAU values."),
    "NOT_CONFIGURED": (503, "License checker is not configured."),
    "MODELGUARD_AUTH_FAILED": (502, "License checker credentials need administrator attention."),
    "MODELGUARD_BUSY": (429, "License checker is busy. Try again shortly."),
    "MODELGUARD_TIMEOUT": (504, "The license check did not finish before its time limit."),
    "MODELGUARD_INVALID_RESPONSE": (502, "License checker returned an unreadable or incomplete report."),
    "MODELGUARD_ENDPOINT_MISSING": (503, "License checker needs an administrator update."),
    "MODELGUARD_UNAVAILABLE": (502, "The license checker is unavailable."),
    "INVALID_ORIGIN": (403, "This request must come from the intake application."),
    "INVALID_JSON": (400, "Send a valid JSON object for the license check."),
}


class LicenseCheckError(Exception):
    def __init__(self, code, message=None):
        self.code = code
        self.status, default_message = ERRORS[code]
        super().__init__(message or default_message)


def build_request(fields):
    if not isinstance(fields, dict) or set(fields) - {"model_id", "use_case", "mau"}:
        raise LicenseCheckError("INVALID_REQUEST")

    model_id = fields.get("model_id")
    if not isinstance(model_id, str) or len(model_id) > 193 or model_id.count("/") != 1:
        raise LicenseCheckError("INVALID_REQUEST")
    organization, model = model_id.split("/", 1)
    if (len(organization) > 96 or len(model) > 96
            or not MODEL_COMPONENT.fullmatch(organization)
            or not MODEL_COMPONENT.fullmatch(model)
            or ".." in model_id or "--" in model_id or model.lower().endswith(".git")):
        raise LicenseCheckError("INVALID_REQUEST")

    use_case = fields.get("use_case")
    if not isinstance(use_case, str) or use_case not in USE_CASES:
        raise LicenseCheckError("INVALID_REQUEST")

    payload = {"model_id": model_id, "use_case": use_case}
    if "mau" in fields:
        mau = fields["mau"]
        if type(mau) is not int or not 0 <= mau <= MAX_SAFE_INTEGER:
            raise LicenseCheckError("INVALID_REQUEST")
        payload["mau"] = mau
    return payload


def _is_record(value):
    return isinstance(value, dict)


def _bounded_string(value, maximum, allow_empty=False):
    return (isinstance(value, str) and len(value) <= maximum
            and (allow_empty or bool(value)) and not any(ord(char) < 32 and char not in "\t\n\r" for char in value))


def validate_report(value, expected):
    """Validate and return a complete native report with no temp-path leakage."""
    if not _is_record(value) or value.get("status") != "completed":
        raise LicenseCheckError("MODELGUARD_INVALID_RESPONSE")
    scan = value.get("scan")
    provenance = value.get("provenance")
    if not _is_record(scan) or not _is_record(provenance):
        raise LicenseCheckError("MODELGUARD_INVALID_RESPONSE")

    if (not _bounded_string(scan.get("timestamp"), 64)
            or scan.get("directory") != "modelguard-preview"
            or not _is_record(scan.get("config"))):
        raise LicenseCheckError("MODELGUARD_INVALID_RESPONSE")
    try:
        datetime.fromisoformat(scan["timestamp"].replace("Z", "+00:00"))
    except (TypeError, ValueError):
        raise LicenseCheckError("MODELGUARD_INVALID_RESPONSE") from None

    config = scan["config"]
    if (config.get("useCase") != expected["use_case"]
            or config.get("outputFormat") != "json"
            or config.get("failOn") != "error"
            or config.get("directory") != "modelguard-preview"):
        raise LicenseCheckError("MODELGUARD_INVALID_RESPONSE")
    if "mau" in expected and config.get("mau") != expected["mau"]:
        raise LicenseCheckError("MODELGUARD_INVALID_RESPONSE")
    if "mau" not in expected and "mau" in config:
        raise LicenseCheckError("MODELGUARD_INVALID_RESPONSE")

    models = scan.get("models")
    issues = scan.get("issues")
    summary = scan.get("summary")
    if not isinstance(models, list) or len(models) != 1 or not isinstance(issues, list) or len(issues) > 100:
        raise LicenseCheckError("MODELGUARD_INVALID_RESPONSE")
    model = models[0]
    if (not _is_record(model) or model.get("id") != expected["model_id"]
            or not _bounded_string(model.get("name"), 512)
            or model.get("source") not in SOURCES
            or not _bounded_string(model.get("filePath"), 1024)
            or model.get("filePath").startswith(("/", "\\"))
            or re.match(r"^[A-Za-z]:[\\/]", model.get("filePath"))
            or ".." in model.get("filePath").replace("\\", "/").split("/")
            or model.get("confidence") not in {"high", "medium", "low"}):
        raise LicenseCheckError("MODELGUARD_INVALID_RESPONSE")
    if "resolvedLicense" in model and not _bounded_string(model["resolvedLicense"], 256):
        raise LicenseCheckError("MODELGUARD_INVALID_RESPONSE")
    if "line" in model and (type(model["line"]) is not int or model["line"] < 1):
        raise LicenseCheckError("MODELGUARD_INVALID_RESPONSE")

    model_errors = set()
    model_warnings = set()
    for issue in issues:
        if (not _is_record(issue) or issue.get("modelId") != expected["model_id"]
                or issue.get("severity") not in SEVERITIES
                or not _bounded_string(issue.get("modelName"), 512)
                or not _bounded_string(issue.get("licenseId"), 256)
                or not _bounded_string(issue.get("licenseName"), 512)
                or not _bounded_string(issue.get("category"), 256)
                or not _bounded_string(issue.get("message"), 4096)
                or not _bounded_string(issue.get("recommendation"), 4096)
                or not _bounded_string(issue.get("filePath"), 1024)
                or issue.get("filePath").startswith(("/", "\\"))
                or re.match(r"^[A-Za-z]:[\\/]", issue.get("filePath"))
                or ".." in issue.get("filePath").replace("\\", "/").split("/")):
            raise LicenseCheckError("MODELGUARD_INVALID_RESPONSE")
        if "line" in issue and (type(issue["line"]) is not int or issue["line"] < 1):
            raise LicenseCheckError("MODELGUARD_INVALID_RESPONSE")
        if issue["severity"] == "error":
            model_errors.add(issue["modelId"])
        elif issue["severity"] == "warning":
            model_warnings.add(issue["modelId"])

    if not _is_record(summary):
        raise LicenseCheckError("MODELGUARD_INVALID_RESPONSE")
    counts = (summary.get("totalModels"), summary.get("compliant"), summary.get("warnings"), summary.get("violations"))
    if any(type(count) is not int or count < 0 for count in counts):
        raise LicenseCheckError("MODELGUARD_INVALID_RESPONSE")
    warning_only = model_warnings - model_errors
    expected_counts = (1, 1 - len(model_errors) - len(warning_only), len(warning_only), len(model_errors))
    if counts != expected_counts:
        raise LicenseCheckError("MODELGUARD_INVALID_RESPONSE")

    if (provenance.get("mode") != "model-id-preview"
            or not _revision(provenance.get("sourceRevision"))
            or not _revision(provenance.get("overlayRevision"))
            or not (provenance.get("licenseDatabaseSha256") == "unknown"
                    or re.fullmatch(r"[0-9a-f]{64}", str(provenance.get("licenseDatabaseSha256", ""))))):
        raise LicenseCheckError("MODELGUARD_INVALID_RESPONSE")

    try:
        json.dumps(value, allow_nan=False)
    except (ValueError, TypeError, RecursionError):
        raise LicenseCheckError("MODELGUARD_INVALID_RESPONSE") from None
    return value


def _revision(value):
    return value == "unknown" or (isinstance(value, str) and bool(re.fullmatch(r"[0-9a-fA-F]{7,64}", value)))


def _load_token(path):
    if not path:
        raise LicenseCheckError("NOT_CONFIGURED")
    try:
        with open(path, "rb") as secret_file:
            raw = secret_file.read(4097)
    except OSError:
        raise LicenseCheckError("NOT_CONFIGURED") from None
    if not raw or len(raw) > 4096:
        raise LicenseCheckError("NOT_CONFIGURED")
    try:
        token = raw.decode("utf-8").rstrip("\r\n")
    except UnicodeDecodeError:
        raise LicenseCheckError("NOT_CONFIGURED") from None
    if not token or any(char.isspace() for char in token) or any(ord(char) < 32 for char in token):
        raise LicenseCheckError("NOT_CONFIGURED")
    return token


def _remaining(deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError
    return remaining


def _decode_json(data):
    def reject_constant(_value):
        raise ValueError
    return json.loads(data.decode("utf-8"), parse_constant=reject_constant)


def _post_json(url, timeout, ca_file, token, payload):
    try:
        target = urlsplit(url)
        if (target.scheme not in {"http", "https"} or not target.hostname
                or target.username is not None or target.password is not None
                or target.query or target.fragment or target.path != "/api/license-check"):
            raise ValueError
        port = target.port
        seconds = int(timeout)
        if not 1 <= seconds <= 30:
            raise ValueError
        context = ssl.create_default_context(cafile=ca_file or None) if target.scheme == "https" else None
    except (TypeError, ValueError, OSError):
        raise LicenseCheckError("NOT_CONFIGURED") from None

    transport = http.client.HTTPSConnection if target.scheme == "https" else http.client.HTTPConnection
    connection = transport(target.hostname, port, timeout=min(seconds, 5), **({"context": context} if context else {}))
    deadline = time.monotonic() + seconds
    body = json.dumps(payload, separators=(",", ":"), allow_nan=False).encode("utf-8")
    try:
        connection.connect()
        sock = connection.sock
        sock.settimeout(_remaining(deadline))
        connection.request("POST", target.path, body=body, headers={
            "Authorization": "Bearer " + token,
            "Content-Type": "application/json",
            "Accept": "application/json",
        })
        with connection.getresponse() as response:
            if 300 <= response.status < 400:
                raise LicenseCheckError("MODELGUARD_UNAVAILABLE")
            if response.status == 404:
                raise LicenseCheckError("MODELGUARD_ENDPOINT_MISSING")
            if response.status in {401, 403}:
                raise LicenseCheckError("MODELGUARD_AUTH_FAILED")
            if response.status == 429:
                raise LicenseCheckError("MODELGUARD_BUSY")
            if response.status == 504:
                raise LicenseCheckError("MODELGUARD_TIMEOUT")
            if response.status == 400:
                raise LicenseCheckError("MODELGUARD_INVALID_RESPONSE")
            if response.status != 200:
                raise LicenseCheckError("MODELGUARD_UNAVAILABLE")
            content_type = response.getheader("Content-Type", "").split(";", 1)[0].strip().lower()
            if content_type != "application/json":
                raise LicenseCheckError("MODELGUARD_INVALID_RESPONSE")
            data = bytearray()
            while len(data) <= MAX_RESPONSE_BYTES:
                sock.settimeout(_remaining(deadline))
                part = response.read1(min(65536, MAX_RESPONSE_BYTES + 1 - len(data)))
                if not part:
                    break
                data.extend(part)
            if len(data) > MAX_RESPONSE_BYTES:
                raise LicenseCheckError("MODELGUARD_INVALID_RESPONSE")
            try:
                result = _decode_json(bytes(data))
            except (ValueError, UnicodeDecodeError, RecursionError):
                raise LicenseCheckError("MODELGUARD_INVALID_RESPONSE") from None
            return result
    except TimeoutError:
        raise LicenseCheckError("MODELGUARD_TIMEOUT") from None
    except LicenseCheckError:
        raise
    except (OSError, http.client.HTTPException):
        raise LicenseCheckError("MODELGUARD_UNAVAILABLE") from None
    finally:
        connection.close()


def check_license(url, timeout, token_file, ca_file, fields):
    payload = build_request(fields)
    token = _load_token(token_file)
    result = _post_json(url, timeout, ca_file, token, payload)
    return validate_report(result, payload)
