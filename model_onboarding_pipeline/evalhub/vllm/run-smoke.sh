#!/usr/bin/env bash
# Submit the fixed fixture once. Keep its TaskRun and evaluation ID for inspection.
set -euo pipefail
cd -- "$(dirname -- "$0")"
clients=modelops-evalhub-clients
oc -n "$clients" get namespace "$clients" -o name >/dev/null
oc apply -f smoke-rbac.yaml -f smoke-task.yaml
oc -n "$clients" wait --for=jsonpath='{.data.service-ca\.crt}' configmap/evalhub-smoke-service-ca --timeout=2m
run=$(oc -n "$clients" create -f smoke-run.yaml -o name)
printf 'Created %s in %s\n' "$run" "$clients"
deadline=$((SECONDS + 1260))
while (( SECONDS < deadline )); do
    status=$(oc -n "$clients" --request-timeout=15s get "$run" -o 'jsonpath={.status.conditions[?(@.type=="Succeeded")].status}')
    case "$status" in
        True)
            oc -n "$clients" get "$run" -o 'jsonpath={range .status.results[*]}{.name}{" = "}{.value}{"\n"}{end}'
            exit 0
            ;;
        False) break ;;
    esac
    sleep 5
done
printf 'Inspect the fixed fixture TaskRun and its step log:\n  oc -n %s describe %s\n  oc -n %s logs -l tekton.dev/taskRun=%s -c step-submit-and-check\n' \
    "$clients" "$run" "$clients" "${run#*/}" >&2
exit 1
