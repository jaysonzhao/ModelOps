#!/usr/bin/env bash
# Explicit administrator opt-in for the project-local EvalHub.
set -euo pipefail

if (( $# )); then
    echo "Usage: enable-lighteval.sh" >&2
    exit 2
fi
oc_vllm() { oc --request-timeout=15s -n vllm "$@"; }
hub=evalhubs.v1.trustyai.opendatahub.io/evalhub

inspect() {
    oc_vllm get "$hub" -o json | python3 -c '
import json, sys
try:
    hub = json.load(sys.stdin)
except (ValueError, OSError):
    sys.exit("Could not read vllm/evalhub. Confirm the instance exists and is accessible.")
spec, status = hub["spec"], hub.get("status", {})
if spec.get("tenancy") != "single":
    sys.exit("The vllm/evalhub instance must use single tenancy.")
providers = spec.get("providers")
if not isinstance(providers, list):
    sys.exit("spec.providers is implicit. Review the operator defaults and set the full desired provider list explicitly first.")
if "lighteval" in providers:
    ready = any(c.get("type") == "Ready" and c.get("status") == "True" for c in status.get("conditions", []))
    print("active" if ready and "lighteval" in (status.get("activeProviders") or []) else "requested")
else:
    print(json.dumps([
        {"op": "test", "path": "/metadata/resourceVersion", "value": hub["metadata"]["resourceVersion"]},
        {"op": "add", "path": "/spec/providers/-", "value": "lighteval"}
    ]))
'
}

# Guard against concurrent edits to the instance. A new attempt rereads the list.
for attempt in 1 2 3; do
    state=$(inspect)
    case "$state" in active|requested) break ;; esac
    if oc_vllm patch "$hub" --type=json -p "$state"; then break; fi
    if (( attempt == 3 )); then
        echo "Could not append lighteval. Check patch permissions, admission and concurrent edits to vllm/evalhub." >&2
        exit 1
    fi
    sleep 1
done

deadline=$((SECONDS + 180))
while (( SECONDS < deadline )); do
    state=$(inspect)
    case "$state" in
        active)
            echo "vllm/evalhub is Ready and lists lighteval in status.activeProviders."
            echo "Run bash verify-reader.sh to check the catalog served to the pipeline."
            exit 0 ;;
        requested) sleep 3 ;;
        *) echo "lighteval was removed from spec.providers during reconciliation." >&2; exit 1 ;;
    esac
done
echo "lighteval is requested but the operator did not report Ready with lighteval active within three minutes. Inspect oc -n vllm describe $hub." >&2
exit 1
