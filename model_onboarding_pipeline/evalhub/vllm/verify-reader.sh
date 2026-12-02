#!/usr/bin/env bash
# Run the checks from vllm using the exact credential consumed by the Tekton task.
set -euo pipefail

here=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
oc_vllm() { oc --request-timeout=10s -n vllm "$@"; }

oc_vllm get secret modelops-garak-evalhub-reader -o name >/dev/null
job=$(oc_vllm create -f "$here/verify-job.yaml" -o name)
printf 'Started %s in vllm.\n' "$job"

# Read either terminal condition so authorization failures surface immediately.
deadline=$((SECONDS + 210))
while (( SECONDS < deadline )); do
  status=$(oc_vllm get "$job" -o 'jsonpath={range .status.conditions[?(@.status=="True")]}{.type}{" "}{end}')
  case " $status " in
    *" Complete "*) oc_vllm logs "$job"; exit 0 ;;
    *" Failed "*|*" FailureTarget "*) break ;;
  esac
  sleep 2
done

oc_vllm logs "$job" --pod-running-timeout=5s >&2 || true
printf 'Check failed or timed out. Inspect oc -n vllm describe %s\n' "$job" >&2
exit 1
