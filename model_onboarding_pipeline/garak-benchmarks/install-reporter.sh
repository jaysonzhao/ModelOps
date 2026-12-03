#!/usr/bin/env bash
# Build/install the report reader, result gate and separate EvalHub submitter.
set -euo pipefail
ns="${PIPELINE_NS:-vllm}"
here="$(cd "$(dirname "$0")" && pwd)"
stream=modelops-garak-benchmark-reporter
definitions="$here/../model-intake-pipeline/pipeline"
image="${GARAK_BENCHMARK_REPORTER_IMAGE:-}"

if [[ "$#" == 1 && "$1" == --build ]]; then
  context="$(mktemp -d)"
  trap 'rm -rf "$context"' EXIT
  cp "$here/Dockerfile" "$here/../owasp-scan/benchmark_reports.py" \
    "$here/evalhub_reader.py" "$here/garak_logs.py" "$here/normalize_evalhub_result.py" "$context/"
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

install_task() {
  local name="$1" step="$2" installed
  oc -n "$ns" create --dry-run=client -f "$definitions/$name-task.yaml" -o json |
    python3 -c '
import json, sys
task = json.load(sys.stdin)
name, step, image = sys.argv[1:]
if task["metadata"]["name"] != name or [s["name"] for s in task["spec"]["steps"]] != [step]:
    raise SystemExit("Unexpected Task name or steps for " + name)
task["spec"]["steps"][0]["image"] = image
json.dump(task, sys.stdout)
' "$name" "$step" "$image" | oc -n "$ns" apply -f -
  installed="$(oc -n "$ns" get task "$name" -o "jsonpath={.spec.steps[?(@.name==\"$step\")].image}")"
  [[ "$installed" == "$image" ]] || { echo "Installed $name image differs from $image." >&2; return 1; }
  echo "Installed $name using $image"
}

install_task verify-garak-benchmark-result verify
install_task garak-benchmark-reports import-reports
oc -n "$ns" apply -f "$definitions/submit-garak-benchmark-task.yaml"
installed="$(oc -n "$ns" get task submit-garak-benchmark -o jsonpath='{.metadata.name}')"
[[ "$installed" == submit-garak-benchmark ]] || {
  echo 'The separate EvalHub producer Task was not installed.' >&2
  exit 1
}
echo 'Installed submit-garak-benchmark (the reporting Task remains read-only).'
