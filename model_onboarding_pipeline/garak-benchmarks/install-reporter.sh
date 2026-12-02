#!/usr/bin/env bash
set -euo pipefail
ns="${PIPELINE_NS:-vllm}"
here="$(cd "$(dirname "$0")" && pwd)"
stream=modelops-garak-benchmark-reporter
task="$here/../model-intake-pipeline/pipeline/garak-benchmark-reports-task.yaml"
image="${GARAK_BENCHMARK_REPORTER_IMAGE:-}"

if [[ "$#" == 1 && "$1" == --build ]]; then
  context="$(mktemp -d)"
  trap 'rm -rf "$context"' EXIT
  cp "$here/Dockerfile" "$here/../owasp-scan/benchmark_reports.py" "$context/"
  if ! oc -n "$ns" get bc "$stream" >/dev/null 2>&1; then
    oc -n "$ns" new-build --name="$stream" --strategy=docker --binary --to="$stream:v1"
  fi
  build="$(oc -n "$ns" start-build "$stream" --from-dir="$context" -o name)"
  deadline=$((SECONDS + 1800))
  while :; do
    phase="$(oc -n "$ns" get "$build" -o jsonpath='{.status.phase}')"
    case "$phase" in
      Complete) break ;;
      Failed|Cancelled|Error) echo "$build finished with $phase" >&2; exit 1 ;;
    esac
    if (( SECONDS >= deadline )); then
      echo "Timed out waiting for $build" >&2
      exit 1
    fi
    sleep 5
  done
  digest="$(oc -n "$ns" get "$build" -o jsonpath='{.status.output.to.imageDigest}')"
  repository="$(oc -n "$ns" get is "$stream" -o jsonpath='{.status.dockerImageRepository}')"
  image="$repository@$digest"
elif [[ "$#" != 0 ]]; then
  echo 'Usage: install-reporter.sh [--build]' >&2
  exit 2
elif [[ -z "$image" ]]; then
  image="$(oc -n "$ns" get istag "$stream:v1" -o jsonpath='{.image.dockerImageReference}')"
fi
if [[ ! "$image" =~ ^[a-zA-Z0-9._:/-]+@sha256:[0-9a-f]{64}$ ]]; then
  echo 'Expected a digest-pinned reporter image. Build it with --build or set GARAK_BENCHMARK_REPORTER_IMAGE.' >&2
  exit 1
fi

oc -n "$ns" create --dry-run=client -f "$task" -o json |
  python3 -c '
import json, sys
task = json.load(sys.stdin)
steps = task["spec"]["steps"]
if [s["name"] for s in steps] != ["import-reports"]:
    raise SystemExit("Unexpected benchmark report Task steps.")
steps[0]["image"] = sys.argv[1]
json.dump(task, sys.stdout)
' "$image" | oc -n "$ns" apply -f -
installed="$(oc -n "$ns" get task garak-benchmark-reports -o jsonpath='{.spec.steps[?(@.name=="import-reports")].image}')"
[[ "$installed" == "$image" ]] || { echo "Installed report Task image differs from $image." >&2; exit 1; }
echo "Installed garak-benchmark-reports using $image"
