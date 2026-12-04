"""Client for the normalized recommendation API on the ConfigIQ web Service."""

import http.client
import json
import re
import time
from urllib.parse import urlsplit


MAX_RESPONSE_BYTES = 256 * 1024
MAX_SAFE_NUMBER = 2**53 - 1
MODEL_PART = r"[A-Za-z0-9_](?:[A-Za-z0-9_.-]{0,94}[A-Za-z0-9_])?"
TOKEN_PREFIX = re.compile(r"(?:hf_|sk-|gh[pousr]_|github_pat_|glpat-)", re.IGNORECASE)
ALLOWED_FIELDS = {"model_path", "system", "isl", "osl", "ttft", "tpot", "target_concurrency", "target_request_rate"}
ERRORS = {
    "INVALID_REQUEST": (400, "ConfigIQ could not validate these sizing inputs."),
    "MODEL_NOT_FOUND": (422, "ConfigIQ could not resolve this model ID."),
    "AISIM_NO_CONFIGURATION": (422, "ConfigIQ found no configuration meeting these workload targets on this system."),
    "AISIM_UNSUPPORTED": (422, "ConfigIQ does not support this model, system or workload combination."),
    "AISIM_BUSY": (429, "ConfigIQ is busy. Try again shortly."),
    "AISIM_TIMEOUT": (504, "ConfigIQ did not finish before the recommendation timeout. Try again or adjust the workload."),
    "AISIM_NOT_CONFIGURED": (503, "The ConfigIQ recommendation service is not configured."),
    "AISIM_INVALID_RESPONSE": (502, "ConfigIQ returned an unreadable or incomplete recommendation."),
    "AISIM_UNAVAILABLE": (502, "The ConfigIQ recommendation service is unavailable."),
}


class RecommendationError(Exception):
    def __init__(self, code, message=None):
        self.code = code
        self.status, default_message = ERRORS[code]
        super().__init__(message or default_message)


def _positive_number(value):
    return type(value) in (int, float) and 0 < value <= MAX_SAFE_NUMBER


def build_request(fields):
    if not isinstance(fields, dict) or fields.keys() - ALLOWED_FIELDS:
        raise RecommendationError("INVALID_REQUEST", "Send only the supported model and workload fields.")
    model = fields.get("model_path")
    if (not isinstance(model, str) or not re.fullmatch(f"(?:{MODEL_PART}/)?{MODEL_PART}", model)
            or ".." in model or "--" in model or model.endswith(".git")):
        raise RecommendationError("INVALID_REQUEST", "Enter a Hugging Face model ID, such as gpt2 or namespace/model.")
    if "/" not in model and (TOKEN_PREFIX.match(model) or re.fullmatch(r"(?:AKIA|ASIA)[A-Z0-9]{16}", model)):
        raise RecommendationError("INVALID_REQUEST", "Enter a public model identifier without credentials.")
    system = fields.get("system")
    if not isinstance(system, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", system):
        raise RecommendationError("INVALID_REQUEST", "Enter a ConfigIQ system ID, such as h200_sxm.")
    if ("target_request_rate" in fields) == ("target_concurrency" in fields):
        raise RecommendationError("INVALID_REQUEST", "Specify one load target, concurrency or request rate.")
    load_key = "target_request_rate" if "target_request_rate" in fields else "target_concurrency"
    payload = {**fields, "tpot": fields.get("tpot", 30)}
    for key in ("isl", "osl", "ttft", "tpot", load_key):
        value = payload.get(key)
        if not _positive_number(value):
            raise RecommendationError("INVALID_REQUEST", f"{key} must be a finite positive number.")
        if key in ("isl", "osl", "target_concurrency") and type(value) is not int:
            raise RecommendationError("INVALID_REQUEST", f"{key} must be a positive whole number.")
    return {**payload, "simulator": "aisim", "backend": "vllm", "objective": "min_gpus", "sla_mode": "enforce", "top_n": 1}


def _remaining(deadline):
    seconds = deadline - time.monotonic()
    if seconds <= 0:
        raise TimeoutError
    return seconds


def _read_json(url, timeout, payload):
    try:
        target = urlsplit(url)
        if (target.scheme not in {"http", "https"} or not target.hostname or target.username is not None
                or target.password is not None or target.query or target.fragment or target.path != "/api/recommend"):
            raise ValueError
        port = target.port
        seconds = int(timeout)
        if not 1 <= seconds <= 105:
            raise ValueError
    except (TypeError, ValueError):
        raise RecommendationError("AISIM_NOT_CONFIGURED") from None

    transport = http.client.HTTPSConnection if target.scheme == "https" else http.client.HTTPConnection
    deadline = time.monotonic() + seconds
    connection = transport(target.hostname, port, timeout=min(seconds, 5))
    try:
        connection.connect()
        # Keep the socket handle even for a response with Connection: close.
        sock = connection.sock
        sock.settimeout(_remaining(deadline))
        connection.request("POST", target.path, body=json.dumps(payload).encode(),
                           headers={"Content-Type": "application/json", "Accept": "application/json"})
        with connection.getresponse() as response:
            if 300 <= response.status < 400:
                raise RecommendationError("AISIM_UNAVAILABLE")
            data = bytearray()
            while not response.isclosed() and len(data) <= MAX_RESPONSE_BYTES:
                sock.settimeout(_remaining(deadline))
                part = response.read1(min(65536, MAX_RESPONSE_BYTES + 1 - len(data)))
                if not part:
                    break
                data.extend(part)
            if len(data) > MAX_RESPONSE_BYTES:
                raise RecommendationError("AISIM_INVALID_RESPONSE")
            try:
                result = json.loads(data)
            except (ValueError, RecursionError):
                result = None
            return response.status, result
    except TimeoutError:
        raise RecommendationError("AISIM_TIMEOUT") from None
    except (OSError, http.client.HTTPException):
        raise RecommendationError("AISIM_UNAVAILABLE") from None
    finally:
        connection.close()


def recommend(url, timeout, payload):
    status, result = _read_json(url, timeout, payload)
    if not isinstance(result, dict):
        result = {}
    if status != 200 or result.get("status") == "failed":
        error = result.get("error")
        code = error.get("code") if isinstance(error, dict) else None
        detail = error.get("message") if isinstance(error, dict) else None
        # AISim currently reports unsupported Hugging Face architectures with
        # the generic AISIM_UNAVAILABLE code. Normalize that known response
        # so the intake UI does not imply that the service is down.
        if (code == "AISIM_UNAVAILABLE" and isinstance(detail, str)
                and "architecture" in detail.casefold() and "not supported" in detail.casefold()):
            code = "AISIM_UNSUPPORTED"
        if not isinstance(code, str) or code not in ERRORS:
            code = {400: "INVALID_REQUEST", 429: "AISIM_BUSY", 504: "AISIM_TIMEOUT"}.get(status, "AISIM_UNAVAILABLE")
        raise RecommendationError(code)
    sizing = result.get("recommendation")
    if (result.get("status") != "completed" or not isinstance(sizing, dict)
            or not _positive_number(sizing.get("gpusNeeded"))):
        raise RecommendationError("AISIM_INVALID_RESPONSE")
    # Omit ConfigIQ's debug command transcripts, engine files and prediction internals.
    keys = ("status", "requestId", "simulator", "mode", "recommendation", "performance", "throughput",
            "memoryAvailable", "memory", "metadata", "warnings", "engineVersion", "phases", "concurrencyTarget")
    summary = {key: result[key] for key in keys if key in result}
    try:
        json.dumps(summary, allow_nan=False)
    except (ValueError, RecursionError):
        raise RecommendationError("AISIM_INVALID_RESPONSE") from None
    return summary
